import { act, renderHook, waitFor } from '@testing-library/react';
import { useLogStreamer } from './useLogStreamer';

// `streamFn` and `streamArgs` are effect dependencies, so they have to be
// stable across renders or the hook restarts its stream forever.
const STREAM_ARGS = {};

function streamOf(chunks, { ends = true } = {}) {
  return async ({ onNewLog }) => {
    for (const chunk of chunks) {
      onNewLog(chunk);
    }
    // A stream that never closes is the only way to see what the hook has
    // rendered *while* output is still arriving, as opposed to what it
    // flushes on the way out.
    if (!ends) await new Promise(() => {});
  };
}

async function linesFrom(chunks, options = {}) {
  const streamFn = streamOf(chunks);
  const { result } = renderHook(() =>
    useLogStreamer({
      streamFn,
      streamArgs: STREAM_ARGS,
      flushIntervalMs: 0,
      ...options,
    })
  );
  await waitFor(() => expect(result.current.isLoading).toBe(false));
  await waitFor(() => expect(result.current.lines.length).toBeGreaterThan(0));
  return result.current.lines;
}

describe('useLogStreamer line assembly', () => {
  it('joins a line split across chunks', async () => {
    expect(await linesFrom(['par', 'tial line\n'])).toEqual(['partial line']);
  });

  it('emits the last line when the stream ends without a newline', async () => {
    expect(await linesFrom(['one\n', 'two'])).toEqual(['one', 'two']);
  });

  // The last line used to be pushed raw: no ANSI stripping, no drop filter
  // and no length cap, unlike every line before it.
  it('strips ANSI from the last line, like any other line', async () => {
    expect(await linesFrom(['\x1b[32mgreen\x1b[0m\n', '\x1b[31mred'])).toEqual([
      'green',
      'red',
    ]);
  });

  it('drops a control line that arrives last, like any other line', async () => {
    const lines = await linesFrom([
      'real output\n',
      '<sky-payload>{"returncode": 0}</sky-payload>',
    ]);
    expect(lines).toEqual(['real output']);
  });

  it('bounds a carry built from many newline-free chunks', async () => {
    const chunks = Array.from({ length: 20 }, () => 'y'.repeat(10));
    const lines = await linesFrom(chunks, { maxLineChars: 30 });
    // One truncated line, not twenty, and not one 200-character line.
    expect(lines).toEqual(['y'.repeat(30) + ' … [truncated]']);
  });

  // The bound has to act during the stream, not on the way out: an
  // unbounded carry produces the same final render, and differs only in
  // how much of it the browser was holding while the job ran.
  it('surfaces an over-long line while the stream is still open', async () => {
    const streamFn = streamOf(
      Array.from({ length: 20 }, () => 'y'.repeat(10)),
      { ends: false }
    );
    const { result } = renderHook(() =>
      useLogStreamer({
        streamFn,
        streamArgs: STREAM_ARGS,
        flushIntervalMs: 0,
        maxLineChars: 30,
      })
    );
    await waitFor(() => expect(result.current.lines).toHaveLength(1));
    expect(result.current.lines[0]).toBe('y'.repeat(30) + ' … [truncated]');
    // Still streaming: this is not the end-of-stream flush.
    expect(result.current.isLoading).toBe(true);
  });

  it('discards the rest of an over-long line, then resumes', async () => {
    const lines = await linesFrom(
      ['z'.repeat(60), 'still the same line\n', 'next line\n'],
      { maxLineChars: 10 }
    );
    expect(lines).toEqual(['z'.repeat(10) + ' … [truncated]', 'next line']);
  });

  it('keeps ordinary lines intact around an over-long one', async () => {
    const lines = await linesFrom(['a\n', 'b'.repeat(40) + '\n', 'c\n'], {
      maxLineChars: 10,
    });
    expect(lines).toEqual(['a', 'b'.repeat(10) + ' … [truncated]', 'c']);
  });

  // The cap is on what the user sees. Measuring the carry with its escape
  // sequences still in it cuts a colour-heavy line short of the cap - and
  // without the truncation marker, so nothing shows that text was dropped.
  it('measures the carry by visible length, not by escape sequences', async () => {
    const lines = await linesFrom(['\x1b[32mabc\x1b[0m', 'def\n'], {
      maxLineChars: 10,
    });
    expect(lines).toEqual(['abcdef']);
  });

  // A progress bar's last update usually arrives without a trailing
  // newline. Pushing it straight into the buffer leaves the previous
  // update sitting in the progress map, so the bar renders twice.
  it('collapses a final progress update onto its predecessor', async () => {
    const lines = await linesFrom(['(w1) 50%|##\n', '(w1) 100%|####']);
    expect(lines).toEqual(['(w1) 100%|####']);
  });

  // Measuring only what the reader sees leaves the raw carry unbounded for
  // a writer that emits mostly escape sequences: six chunks here carry 48
  // raw characters but 6 visible ones, so the visible cap alone never
  // trips and the carry grows for the length of the stream.
  it('bounds a carry that is almost entirely escape sequences', async () => {
    const streamFn = streamOf(
      Array.from({ length: 6 }, () => '\x1b[0m\x1b[0m\x1b[0mx'),
      { ends: false }
    );
    const { result } = renderHook(() =>
      useLogStreamer({
        streamFn,
        streamArgs: STREAM_ARGS,
        flushIntervalMs: 0,
        maxLineChars: 10,
      })
    );
    // maxRawCarryChars is 40 here, crossed on the fourth chunk.
    await waitFor(() => expect(result.current.lines).toHaveLength(1));
    expect(result.current.lines[0]).toBe('xxxx … [truncated]');
  });
});

describe('useLogStreamer carriage-return handling', () => {
  it('preserves CRLF (\\r\\n) line endings as line breaks', async () => {
    expect(await linesFrom(['one\r\ntwo\r\nthree\r\n'])).toEqual([
      'one',
      'two',
      'three',
    ]);
  });

  it('handles CRLF split across chunk boundaries (\\r then \\n)', async () => {
    expect(await linesFrom(['hello\r', '\nworld\r', '\n'])).toEqual([
      'hello',
      'world',
    ]);
  });

  it('overwrites the current line on standalone \\r within a line', async () => {
    expect(await linesFrom(['step 1\rstep 2\rstep 3\n', 'done\n'])).toEqual([
      'step 3',
      'done',
    ]);
  });

  it('overwrites across chunk boundaries and keeps trailing \\r at EOF', async () => {
    expect(
      await linesFrom(['progress 10%\r', 'progress 20%\r', 'progress 30%\r'])
    ).toEqual(['progress 30%']);
  });

  it('renders tqdm-style carriage-return progress bars cleanly', async () => {
    const lines = await linesFrom([
      '\x1b[36mDownloading weights:\x1b[0m   1%| | 8/604\r' +
        'Downloading weights:   3%| | 17/604\r' +
        'Downloading weights:   4%| | 25/604\r',
    ]);
    expect(lines).toEqual(['Downloading weights:   4%| | 25/604']);
  });

  it('keeps the latest tick across many \\r updates without tripping maxLineChars', async () => {
    const chunks = Array.from(
      { length: 100 },
      (_, i) => `Epoch 1: ${i}%|###| ${i}/100\r`
    );
    const lines = await linesFrom(chunks, { maxLineChars: 40 });
    expect(lines).toEqual(['Epoch 1: 99%|###| 99/100']);
  });

  it('does not erase a line when only ANSI codes follow \\r', async () => {
    expect(await linesFrom(['\x1b[32m100%|####\r\x1b[0m\n'])).toEqual([
      '100%|####',
    ]);
  });

  it('does not erase a line when an ANSI reset after \\r splits across chunks', async () => {
    const seq = '\x1b[0m';
    for (let split = 1; split < seq.length; split += 1) {
      expect(
        await linesFrom([
          `\x1b[32m100%|####\r${seq.slice(0, split)}`,
          `${seq.slice(split)}\n`,
        ])
      ).toEqual(['100%|####']);
    }
    // Multi-parameter SGR split byte by byte, and split ANSI followed by new text.
    expect(
      await linesFrom([
        '100%|####\r',
        '\x1b',
        '[',
        '3',
        '2',
        ';',
        '1',
        'm',
        '\n',
      ])
    ).toEqual(['100%|####']);
    expect(await linesFrom(['50%|##\r\x1b[', '32m100%|####\n'])).toEqual([
      '100%|####',
    ]);
  });

  it('still bounds a single over-long segment before \\r', async () => {
    const lines = await linesFrom(
      ['a'.repeat(50) + '\r', 'ignored tail\n', 'next\n'],
      { maxLineChars: 10 }
    );
    expect(lines).toEqual(['a'.repeat(10) + ' … [truncated]', 'next']);
  });

  it('updates \\r progress bars in place while streaming and commits cleanly on \\n', async () => {
    let pushChunk;
    let finishStream;
    const streamFn = () =>
      new Promise((resolve) => {
        finishStream = resolve;
      });
    const controlledStreamFn = ({ onNewLog }) => {
      pushChunk = onNewLog;
      return streamFn();
    };

    const { result } = renderHook(() =>
      useLogStreamer({
        streamFn: controlledStreamFn,
        streamArgs: STREAM_ARGS,
        flushIntervalMs: 0,
      })
    );

    act(() => {
      pushChunk('(w1) 10%|#\n');
    });
    await waitFor(() => expect(result.current.lines).toEqual(['(w1) 10%|#']));

    // In-place \r update for the same process replaces it without duplicating.
    act(() => {
      pushChunk('(w1) 50%|#####\r');
    });
    await waitFor(() =>
      expect(result.current.lines).toEqual(['(w1) 50%|#####'])
    );
    expect(result.current.isLoading).toBe(true);
    expect(result.current.hasReceivedFirstChunk).toBe(true);

    // Final newline commits to progressMapRef and clears liveLine cleanly.
    act(() => {
      pushChunk('(w1) 100%|##########\n');
    });
    await waitFor(() =>
      expect(result.current.lines).toEqual(['(w1) 100%|##########'])
    );

    // Standalone tqdm progress bar without a process prefix updates live too.
    act(() => {
      pushChunk('Downloading: 25%|##\r');
    });
    await waitFor(() =>
      expect(result.current.lines).toEqual([
        '(w1) 100%|##########',
        'Downloading: 25%|##',
      ])
    );

    act(() => {
      pushChunk('Downloading: 75%|#######\r');
    });
    await waitFor(() =>
      expect(result.current.lines).toEqual([
        '(w1) 100%|##########',
        'Downloading: 75%|#######',
      ])
    );

    act(() => {
      pushChunk('\nDone\n');
      finishStream();
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.lines).toEqual([
      'Downloading: 75%|#######',
      'Done',
      '(w1) 100%|##########',
    ]);
  });
});
