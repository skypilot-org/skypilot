// Plugin slots on the shared dialog: without plugins the built-in chrome
// renders; a plugin registered for `ui.dialog` (or one of its parts) renders
// that part instead, with the dashboard's Radix parts so it stays tied to the
// open dialog, and the default rendering to fall back on.
import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from './dialog';

const mockComponents = {};
jest.mock('@/plugins/PluginProvider', () => ({
  __esModule: true,
  usePluginComponents: (slot) => mockComponents[slot] || [],
}));

function register(slot, component) {
  mockComponents[slot] = [{ id: `test-${slot}`, slot, component }];
}

function renderDialog({ onOpenChange = jest.fn(), contentRef } = {}) {
  render(
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent ref={contentRef} className="max-w-xl">
        <DialogHeader>
          <DialogTitle>Delete recipe</DialogTitle>
          <DialogDescription>This cannot be undone.</DialogDescription>
        </DialogHeader>
        <p>Body</p>
        <DialogFooter>
          <button type="button">Delete</button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
  return { onOpenChange };
}

afterEach(() => {
  Object.keys(mockComponents).forEach((slot) => delete mockComponents[slot]);
});

describe('dialog without plugins', () => {
  it('renders the built-in chrome with a left-aligned header', () => {
    renderDialog();

    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveClass('max-w-xl', 'bg-surface');
    expect(dialog).toHaveAccessibleName('Delete recipe');
    expect(dialog).toHaveAccessibleDescription('This cannot be undone.');
    expect(screen.getByRole('button', { name: 'Close' })).toBeInTheDocument();

    const header = screen.getByText('Delete recipe').parentElement;
    expect(header).toHaveClass('text-left');
    expect(header).not.toHaveClass('text-center');
  });
});

describe('ui.dialog slot', () => {
  it('renders the plugin panel with the dashboard Radix parts', () => {
    const received = [];
    register('ui.dialog', (props) => {
      received.push(props);
      const { primitives: P, forwardedRef, className, children } = props;
      return (
        <P.Portal>
          <P.Overlay data-testid="plugin-overlay" />
          <P.Content ref={forwardedRef} className={`plugin-panel ${className}`}>
            {children}
            <P.Close>Dismiss</P.Close>
          </P.Content>
        </P.Portal>
      );
    });
    const contentRef = React.createRef();
    const { onOpenChange } = renderDialog({ contentRef });

    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveClass('plugin-panel', 'max-w-xl');
    expect(dialog).not.toHaveClass('bg-surface');
    expect(contentRef.current).toBe(dialog);
    expect(screen.getByTestId('plugin-overlay')).toBeInTheDocument();
    // The title and description still label the plugin's panel.
    expect(dialog).toHaveAccessibleName('Delete recipe');
    expect(dialog).toHaveAccessibleDescription('This cannot be undone.');
    expect(screen.getByText('Body')).toBeInTheDocument();
    expect(received[0].defaultContent).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('renders the default chrome when the plugin returns defaultContent', () => {
    register('ui.dialog', ({ defaultContent }) => defaultContent);
    const contentRef = React.createRef();
    renderDialog({ contentRef });

    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveClass('max-w-xl', 'bg-surface');
    expect(contentRef.current).toBe(dialog);
    expect(screen.getByRole('button', { name: 'Close' })).toBeInTheDocument();
  });
});

describe('dialog part slots', () => {
  it('replaces the header and footer and passes their props', () => {
    register('ui.dialog.header', ({ children, className }) => (
      <header data-testid="plugin-header" data-class={className}>
        {children}
      </header>
    ));
    register('ui.dialog.footer', ({ children }) => (
      <footer data-testid="plugin-footer">{children}</footer>
    ));
    render(
      <Dialog open>
        <DialogContent aria-describedby={undefined}>
          <DialogHeader className="pr-10">
            <DialogTitle>Rename workspace</DialogTitle>
          </DialogHeader>
          <DialogFooter>
            <button type="button">Save</button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    );

    const header = screen.getByTestId('plugin-header');
    expect(header).toHaveAttribute('data-class', 'pr-10');
    expect(header).toHaveTextContent('Rename workspace');
    expect(screen.getByTestId('plugin-footer')).toContainElement(
      screen.getByRole('button', { name: 'Save' })
    );
  });

  it('replaces the title and description through the Radix parts', () => {
    register('ui.dialog.title', ({ primitives: P, forwardedRef, children }) => (
      <P.Title ref={forwardedRef} className="plugin-title">
        {children}
      </P.Title>
    ));
    register('ui.dialog.description', ({ primitives: P, children }) => (
      <P.Description className="plugin-description">{children}</P.Description>
    ));
    renderDialog();

    const dialog = screen.getByRole('dialog');
    expect(screen.getByText('Delete recipe')).toHaveClass('plugin-title');
    expect(screen.getByText('This cannot be undone.')).toHaveClass(
      'plugin-description'
    );
    expect(dialog).toHaveAccessibleName('Delete recipe');
    expect(dialog).toHaveAccessibleDescription('This cannot be undone.');
  });
});
