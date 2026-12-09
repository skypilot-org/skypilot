import React, { useLayoutEffect, useRef, useState } from 'react';
import PropTypes from 'prop-types';
import { NonCapitalizedTooltip } from '@/components/utils';

// A tooltip can't scroll, so one that repeats the text is cut short when
// very long; "Show more" shows it in full. A tooltip that says something
// else, like a job group's per-task breakdown, stays whole, because
// "Show more" only expands the text.
const TOOLTIP_MAX_CHARS = 500;

function shortenTooltip(tooltip, text) {
  return tooltip === text && tooltip.length > TOOLTIP_MAX_CHARS
    ? `${tooltip.slice(0, TOOLTIP_MAX_CHARS).trimEnd()}…`
    : tooltip;
}

/**
 * Text capped at two lines. When it doesn't fit, it ends in an ellipsis
 * with a "Show more" button below it that expands the full text in place.
 *
 * `tooltip`, when given, shows on hover while the text is cut off, and
 * always when it says more than the text itself.
 */
export function ClampedText({ text, tooltip, className = '' }) {
  const textRef = useRef(null);
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);

  // Show the button only when the collapsed text is actually cut off.
  useLayoutEffect(() => {
    const el = textRef.current;
    if (!el || expanded) return undefined;
    let active = true;
    const check = () => {
      if (active) setOverflows(el.scrollHeight > el.clientHeight + 1);
    };
    check();
    // A late web font can change the line count without resizing the
    // clamped box, so check again once fonts finish loading.
    document.fonts?.ready.then(check);
    const observer =
      typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(check);
    observer?.observe(el);
    return () => {
      active = false;
      observer?.disconnect();
    };
  }, [text, expanded]);

  const hasTooltip = tooltip != null && tooltip !== '';
  const showTooltip =
    hasTooltip && ((overflows && !expanded) || tooltip !== text);

  const body = (
    <div
      ref={textRef}
      className={`break-words ${expanded ? '' : 'line-clamp-2'}`}
    >
      {text}
    </div>
  );

  return (
    <div className={className}>
      {hasTooltip ? (
        // Always wrapped, and only disabled when not needed, so the text
        // element isn't remounted (and unobserved) as `overflows` changes.
        // Above the text, so the bubble doesn't cover "Show more".
        <NonCapitalizedTooltip
          placement="top"
          isDisabled={!showTooltip}
          content={
            <span className="block max-w-md">
              {shortenTooltip(tooltip, text)}
            </span>
          }
        >
          {body}
        </NonCapitalizedTooltip>
      ) : (
        body
      )}
      {(overflows || expanded) && (
        <button
          type="button"
          className="mt-0.5 text-blue-fg hover:underline"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? 'Show less' : 'Show more'}
        </button>
      )}
    </div>
  );
}

ClampedText.propTypes = {
  text: PropTypes.string,
  tooltip: PropTypes.string,
  className: PropTypes.string,
};
