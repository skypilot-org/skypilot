import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { stripAnsiCodes, shouldDropLogLine } from '@/components/utils';

const TRUNCATION_MARK = ' … [truncated]';

// Ceiling on the raw carry, as a multiple of the visible cap. Only reached
// by output whose visible length barely grows - a writer emitting mostly
// escape sequences - where the visible cap alone would never trip.
const RAW_CARRY_FACTOR = 4;

// Matches an incomplete prefix (<= 7 chars) of the CSI sequences stripped by
// stripAnsiCodes (`\x1b[...m/G/K/H`). Used to defer overwrite decisions when
// an ANSI sequence right after `\r` is split across chunk boundaries.
const INCOMPLETE_ANSI_RE = /^\x1b(?:\[(?:[0-9]{1,2}(?:;[0-9]{0,2})?)?)?$/;

// Apply terminal carriage-return (`\r`) overwrites onto a newline-free
// segment. A trailing `\r` keeps `line` intact and sets `pendingCr` so a
// following `\n` (CRLF) completes the line while new visible text overwrites
// it. Pure ANSI sequences (including split CSI prefixes) after `\r` do not
// overwrite.
function applyCarriageReturns(currentLine, pendingCr, pendingAnsi, segment) {
  if (!segment) {
    return { line: currentLine, pendingCr, pendingAnsi };
  }
  const applyPending = (line, ansi, part) => {
    const candidate = ansi + part;
    const remainder = stripAnsiCodes(candidate);
    if (!remainder) {
      return { line, pending: true, ansi: '' };
    }
    if (INCOMPLETE_ANSI_RE.test(remainder)) {
      return { line, pending: true, ansi: remainder };
    }
    return { line: candidate, pending: false, ansi: '' };
  };
  if (!segment.includes('\r')) {
    if (pendingCr) {
      const next = applyPending(currentLine, pendingAnsi, segment);
      return {
        line: next.line,
        pendingCr: next.pending,
        pendingAnsi: next.ansi,
      };
    }
    return {
      line: currentLine + segment,
      pendingCr: false,
      pendingAnsi: '',
    };
  }
  const parts = segment.split('\r');
  let line = currentLine;
  let pending = pendingCr;
  let ansi = pendingAnsi;
  for (let i = 0; i < parts.length; i += 1) {
    const part = parts[i];
    if (part) {
      if (pending) {
        const next = applyPending(line, ansi, part);
        line = next.line;
        pending = next.pending;
        ansi = next.ansi;
      } else {
        line += part;
      }
    }
    if (i < parts.length - 1) {
      pending = true;
      ansi = '';
    }
  }
  return { line, pendingCr: pending, pendingAnsi: ansi };
}

/**
 * Shared log streaming hook used by both managed job and cluster pages.
 */
export function useLogStreamer({
  streamFn,
  streamArgs,
  enabled = true,
  refreshTrigger = 0,
  maxLineChars = 2000,
  maxRenderLines = 5000,
  flushIntervalMs = 100,
  onError = (error) => {
    // mark parameter as used to satisfy lint while keeping signature
    void error;
  },
}) {
  const [logLines, setLogLines] = useState([]);
  const [liveLine, setLiveLine] = useState(null);
  const [isLoading, setIsLoading] = useState(false);
  const [hasReceivedFirstChunk, setHasReceivedFirstChunk] = useState(false);
  const [progressTick, setProgressTick] = useState(0);

  const bufferRef = useRef([]);
  const partialLineRef = useRef('');
  // True when the stream paused on `\r`: `\n` finishes partialLineRef as-is
  // (CRLF), while new visible text overwrites it.
  const pendingCrRef = useRef(false);
  // Bounded (<= 7 chars) incomplete CSI fragment held across chunks while
  // pendingCrRef is true so a split reset like `\r\x1b[` + `0m\n` does not
  // erase partialLineRef.
  const pendingAnsiRef = useRef('');
  // True once the current incomplete line has seen a `\r`, so in-place
  // updates render live while streaming.
  const hasCrRef = useRef(false);
  const liveLineRef = useRef(null);
  // True while discarding the tail of a line already emitted truncated.
  const overLongLineRef = useRef(false);
  const progressMapRef = useRef(new Map());
  const flushTimerRef = useRef(null);
  const controllerRef = useRef(null);
  const hasFirstChunkRef = useRef(false);
  const onErrorRef = useRef(onError);

  useEffect(() => {
    onErrorRef.current = onError;
  }, [onError]);

  const resetState = useCallback(() => {
    bufferRef.current = [];
    partialLineRef.current = '';
    pendingCrRef.current = false;
    pendingAnsiRef.current = '';
    hasCrRef.current = false;
    liveLineRef.current = null;
    overLongLineRef.current = false;
    progressMapRef.current = new Map();
    hasFirstChunkRef.current = false;
    setLogLines([]);
    setLiveLine(null);
    setHasReceivedFirstChunk(false);
  }, []);

  // progressTick triggers recalc when progress updates (progressMapRef is a ref)
  const displayLines = useMemo(() => {
    const progressValues = Array.from(progressMapRef.current.values());
    if (liveLine === null) {
      return [...logLines, ...progressValues];
    }
    if (/\d+%\s*\|/.test(liveLine)) {
      const processMatch = liveLine.match(/^\(([^)]+)\)/);
      if (processMatch && progressMapRef.current.has(processMatch[1])) {
        const merged = new Map(progressMapRef.current);
        merged.set(processMatch[1], liveLine);
        return [...logLines, ...Array.from(merged.values())];
      }
    }
    return [...logLines, ...progressValues, liveLine];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [logLines, progressTick, liveLine]);

  const flushBufferedLines = useCallback(() => {
    if (bufferRef.current.length > 0) {
      const flushed = bufferRef.current;
      bufferRef.current = [];
      setLogLines((prev) => {
        const next = [...prev, ...flushed];
        return next.length > maxRenderLines
          ? next.slice(next.length - maxRenderLines)
          : next;
      });
    }
    const nextLive = liveLineRef.current;
    setLiveLine((prev) => (prev === nextLive ? prev : nextLive));
  }, [maxRenderLines]);

  useEffect(() => {
    let active = true;
    resetState();

    if (!enabled || !streamFn) {
      setIsLoading(false);
      return () => {};
    }

    const controller = new AbortController();
    controllerRef.current = controller;

    const maxRawCarryChars = maxLineChars * RAW_CARRY_FACTOR;

    const clearCarry = () => {
      partialLineRef.current = '';
      pendingCrRef.current = false;
      pendingAnsiRef.current = '';
      hasCrRef.current = false;
      liveLineRef.current = null;
    };

    const scheduleFlush = () => {
      if (flushTimerRef.current) return;
      flushTimerRef.current = setTimeout(() => {
        flushTimerRef.current = null;
        flushBufferedLines();
      }, flushIntervalMs);
    };

    const appendProgressLine = (line) => {
      const processMatch = line.match(/^\(([^)]+)\)/);
      if (processMatch) {
        progressMapRef.current.set(processMatch[1], line);
        setProgressTick((tick) => tick + 1);
        const nextLive = liveLineRef.current;
        setLiveLine((prev) => (prev === nextLive ? prev : nextLive));
        return;
      }
      // Some progress bars (e.g. data processing) do not include a process
      // prefix; fall back to treating them as regular log lines so they render.
      bufferRef.current.push(line);
      if (bufferRef.current.length > maxRenderLines * 2) {
        bufferRef.current = bufferRef.current.slice(
          bufferRef.current.length - maxRenderLines
        );
      }
    };

    // Everything a completed line goes through. The last line of a stream
    // has no trailing newline and used to bypass all of it.
    const finalizeLine = (line) => {
      const cleanLine = stripAnsiCodes(line);
      if (shouldDropLogLine(cleanLine)) return null;
      return cleanLine.length > maxLineChars
        ? cleanLine.slice(0, maxLineChars) + TRUNCATION_MARK
        : cleanLine;
    };

    // Where a finished line lands: a progress bar collapses onto its
    // previous update, everything else appends. Shared with the
    // stream-completion path below, so a final progress update replaces its
    // predecessor instead of appearing beside it.
    const emitLine = (cleanLine) => {
      const isProgressBar = /\d+%\s*\|/.test(cleanLine);
      if (isProgressBar) {
        appendProgressLine(cleanLine);
        return;
      }
      bufferRef.current.push(cleanLine);
      if (bufferRef.current.length > maxRenderLines * 2) {
        bufferRef.current = bufferRef.current.slice(
          bufferRef.current.length - maxRenderLines
        );
      }
    };

    const processChunk = (chunk) => {
      const parts = chunk.split('\n');
      const trailing = parts.pop();

      // maxLineChars only ever applied to lines that had already arrived
      // whole, so output with no newline in it - one very long line, or a
      // writer that never emits `\n` - grew the carry for the length of the
      // stream. Emit such a line once, truncated, then discard the rest of it
      // until its newline shows up: carrying the remainder instead would both
      // regrow the carry and make the dropped tail reappear as a line of its
      // own.
      if (overLongLineRef.current) {
        if (parts.length > 0) {
          parts.shift();
          overLongLineRef.current = false;
          clearCarry();
        } else {
          return;
        }
      }

      const completedLines = [];
      if (parts.length > 0) {
        completedLines.push(
          applyCarriageReturns(
            partialLineRef.current,
            pendingCrRef.current,
            pendingAnsiRef.current,
            parts[0]
          ).line
        );
        for (let i = 1; i < parts.length; i += 1) {
          completedLines.push(
            applyCarriageReturns('', false, '', parts[i]).line
          );
        }
        clearCarry();
      }
      const newLines = completedLines.filter((line) => line.trim());

      if (trailing) {
        if (trailing.includes('\r')) {
          hasCrRef.current = true;
        }
        const updated = applyCarriageReturns(
          partialLineRef.current,
          pendingCrRef.current,
          pendingAnsiRef.current,
          trailing
        );
        partialLineRef.current = updated.line;
        pendingCrRef.current = updated.pendingCr;
        pendingAnsiRef.current = updated.pendingAnsi;
      }

      // Bound the carry on both axes. maxLineChars is a cap on what the
      // reader sees, so measuring the raw string cuts a colour-heavy line
      // short of it; but output that is almost entirely escape sequences
      // keeps a short visible length while the raw string grows without
      // limit, which is the unbounded carry this is here to prevent.
      // Whichever bound trips, the rest of the line is dropped, so what is
      // emitted always says it was truncated.
      let forcedLine = null;
      if (partialLineRef.current) {
        const visible = stripAnsiCodes(partialLineRef.current);
        if (
          visible.length > maxLineChars ||
          partialLineRef.current.length > maxRawCarryChars
        ) {
          if (!shouldDropLogLine(visible)) {
            forcedLine = visible.slice(0, maxLineChars) + TRUNCATION_MARK;
          }
          clearCarry();
          overLongLineRef.current = true;
        } else if (hasCrRef.current) {
          liveLineRef.current =
            visible.trim() && !shouldDropLogLine(visible) ? visible : null;
        }
      } else {
        liveLineRef.current = null;
      }

      if (
        !hasFirstChunkRef.current &&
        (newLines.length > 0 ||
          forcedLine !== null ||
          liveLineRef.current !== null)
      ) {
        hasFirstChunkRef.current = true;
        setHasReceivedFirstChunk(true);
      }

      for (const line of newLines) {
        const cleanLine = finalizeLine(line);
        if (cleanLine !== null) {
          emitLine(cleanLine);
        }
      }
      // After this chunk's completed lines: the carry sits behind them.
      if (forcedLine !== null) {
        emitLine(forcedLine);
      }
      scheduleFlush();
    };

    setIsLoading(true);

    streamFn({
      ...streamArgs,
      onNewLog: (chunk) => {
        if (active) {
          processChunk(chunk);
        }
      },
      signal: controller.signal,
    })
      .then(() => {
        if (!active) return;
        // The stream's last line has no trailing newline; give it the same
        // treatment as every other line rather than pushing it raw. Nothing
        // to emit if it is only the tail of an already-truncated line.
        if (partialLineRef.current.trim() && !overLongLineRef.current) {
          const finalLine = finalizeLine(partialLineRef.current);
          if (finalLine !== null) {
            emitLine(finalLine);
          }
        }
        clearCarry();
        overLongLineRef.current = false;
        flushBufferedLines();
        setIsLoading(false);
      })
      .catch((error) => {
        if (!active || error.name === 'AbortError') return;
        const onErrorCb = onErrorRef.current;
        if (onErrorCb) {
          onErrorCb(error);
        }
        setLogLines((prev) => [
          ...prev,
          `Error fetching logs: ${error.message}`,
        ]);
        setIsLoading(false);
      });

    return () => {
      active = false;
      if (flushTimerRef.current) {
        clearTimeout(flushTimerRef.current);
        flushTimerRef.current = null;
      }
      if (controllerRef.current) {
        controllerRef.current.abort();
        controllerRef.current = null;
      }
      bufferRef.current = [];
      clearCarry();
      overLongLineRef.current = false;
      progressMapRef.current.clear();
    };
  }, [
    streamFn,
    streamArgs,
    enabled,
    refreshTrigger,
    flushBufferedLines,
    flushIntervalMs,
    maxLineChars,
    maxRenderLines,
    resetState,
  ]);

  return {
    lines: displayLines,
    isLoading,
    hasReceivedFirstChunk,
  };
}
