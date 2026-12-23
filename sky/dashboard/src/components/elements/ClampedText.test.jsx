// The NextUI tooltip renders nothing until it is hovered, so replace it with
// a stand-in that exposes whether it is enabled and what it would show.
jest.mock('@/components/utils', () => ({
  __esModule: true,
  NonCapitalizedTooltip: ({ children, content, isDisabled }) => (
    <div data-testid="tooltip" data-disabled={String(Boolean(isDisabled))}>
      <div data-testid="tooltip-content" hidden>
        {content}
      </div>
      {children}
    </div>
  ),
}));

import { fireEvent, render, screen } from '@testing-library/react';
import { ClampedText } from '@/components/elements/ClampedText';

const tooltipEnabled = () =>
  screen.getByTestId('tooltip').dataset.disabled === 'false';
const tooltipText = () => screen.getByTestId('tooltip-content').textContent;
const toggle = () => screen.queryByRole('button');

describe('ClampedText', () => {
  // jsdom has no layout, so scrollHeight and clientHeight are always 0.
  // Mock them to make the clamped text fit or overflow its two lines.
  const mockHeights = (scrollHeight, clientHeight) => {
    jest
      .spyOn(Element.prototype, 'scrollHeight', 'get')
      .mockReturnValue(scrollHeight);
    jest
      .spyOn(Element.prototype, 'clientHeight', 'get')
      .mockReturnValue(clientHeight);
  };
  const fits = () => mockHeights(40, 40);
  const overflows = () => mockHeights(80, 40);

  afterEach(() => {
    jest.restoreAllMocks();
  });

  test('short text with the same tooltip shows no tooltip and no button', () => {
    fits();
    render(<ClampedText text="1x A100" tooltip="1x A100" />);

    expect(tooltipEnabled()).toBe(false);
    expect(toggle()).toBeNull();
  });

  test('text without a tooltip renders without one', () => {
    fits();
    render(<ClampedText text="1x A100" />);

    expect(screen.queryByTestId('tooltip')).toBeNull();
    expect(screen.getByText('1x A100')).toBeInTheDocument();
  });

  test('cut-off text shows the tooltip and expands with Show more', () => {
    overflows();
    const text = 'A100, H100, L4, T4, V100, A10G, L40S, H200';
    render(<ClampedText text={text} tooltip={text} />);

    expect(tooltipEnabled()).toBe(true);
    const body = screen.getByText(text, { selector: '.break-words' });
    expect(body).toHaveClass('line-clamp-2');
    expect(toggle()).toHaveTextContent('Show more');
    expect(toggle()).toHaveAttribute('aria-expanded', 'false');

    fireEvent.click(toggle());

    // Expanded, the full text is on the page, so the tooltip isn't needed.
    expect(body).not.toHaveClass('line-clamp-2');
    expect(toggle()).toHaveTextContent('Show less');
    expect(toggle()).toHaveAttribute('aria-expanded', 'true');
    expect(tooltipEnabled()).toBe(false);

    fireEvent.click(toggle());

    expect(body).toHaveClass('line-clamp-2');
    expect(toggle()).toHaveTextContent('Show more');
    expect(tooltipEnabled()).toBe(true);
  });

  test('a tooltip that differs from the text shows even when the text fits', () => {
    fits();
    render(
      <ClampedText
        text="2 tasks"
        tooltip={'task-1: 1x A100\ntask-2: 1x H100'}
      />
    );

    expect(tooltipEnabled()).toBe(true);
    expect(toggle()).toBeNull();
  });

  test('a tooltip that repeats long text is cut at 500 characters', () => {
    overflows();
    const text = `${'a'.repeat(500)}   ${'b'.repeat(100)}`;
    render(<ClampedText text={text} tooltip={text} />);

    expect(tooltipText()).toBe(`${'a'.repeat(500)}…`);
  });

  test('a long tooltip that differs from the text stays whole', () => {
    fits();
    const tooltip = `task-1: ${'x'.repeat(600)}`;
    render(<ClampedText text="2 tasks" tooltip={tooltip} />);

    expect(tooltipText()).toBe(tooltip);
  });
});
