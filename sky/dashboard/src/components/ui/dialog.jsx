// Adapted from shadcn/ui (https://ui.shadcn.com), MIT License; see
// sky/skylet/LICENSE. Modified by the SkyPilot authors.

import * as React from 'react';
import * as DialogPrimitive from '@radix-ui/react-dialog';

import { cn } from '@/lib/utils';
import { X } from 'lucide-react';
import { usePluginComponents } from '@/plugins/PluginProvider';

const Dialog = DialogPrimitive.Root;

const DialogTrigger = DialogPrimitive.Trigger;

const DialogPortal = DialogPrimitive.Portal;

const DialogClose = DialogPrimitive.Close;

// The Radix dialog parts handed to a plugin that fills a dialog slot. A plugin
// bundles its own copy of Radix, whose parts would not see this dialog's open
// state, so it renders with these instead.
const DIALOG_PRIMITIVES = Object.freeze({
  Portal: DialogPrimitive.Portal,
  Overlay: DialogPrimitive.Overlay,
  Content: DialogPrimitive.Content,
  Close: DialogPrimitive.Close,
  Title: DialogPrimitive.Title,
  Description: DialogPrimitive.Description,
});

// A component registered for one of these slots renders that part of every
// dialog built on this file, in place of the default below. It receives the
// props the part was given, plus:
//   forwardedRef    the ref the part was given, for the element it renders;
//   primitives      DIALOG_PRIMITIVES;
//   defaultContent  the default rendering, to return where it changes nothing.
const DIALOG_SLOTS = Object.freeze({
  content: 'ui.dialog',
  header: 'ui.dialog.header',
  footer: 'ui.dialog.footer',
  title: 'ui.dialog.title',
  description: 'ui.dialog.description',
});

function withPluginSlot(slot, DefaultPart) {
  const Part = React.forwardRef((props, ref) => {
    const [registered] = usePluginComponents(slot);
    const defaultContent = <DefaultPart ref={ref} {...props} />;
    if (!registered) {
      return defaultContent;
    }
    const PluginPart = registered.component;
    return (
      <PluginPart
        {...props}
        forwardedRef={ref}
        primitives={DIALOG_PRIMITIVES}
        defaultContent={defaultContent}
      />
    );
  });
  Part.displayName = DefaultPart.displayName;
  return Part;
}

const DialogOverlay = React.forwardRef(({ className, ...props }, ref) => (
  <DialogPrimitive.Overlay
    ref={ref}
    className={cn(
      'fixed inset-0 z-50 bg-black/50 backdrop-blur-sm data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0',
      className
    )}
    {...props}
  />
));
DialogOverlay.displayName = DialogPrimitive.Overlay.displayName;

const DefaultDialogContent = React.forwardRef(
  ({ className, children, ...props }, ref) => (
    <DialogPortal>
      <DialogOverlay />
      <DialogPrimitive.Content
        ref={ref}
        className={cn(
          'fixed left-[50%] top-[50%] z-50 grid w-full max-w-lg translate-x-[-50%] translate-y-[-50%] gap-4 border border-line bg-surface p-6 shadow-lg duration-200 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95 data-[state=closed]:slide-out-to-left-1/2 data-[state=closed]:slide-out-to-top-[48%] data-[state=open]:slide-in-from-left-1/2 data-[state=open]:slide-in-from-top-[48%] sm:rounded-lg',
          className
        )}
        {...props}
      >
        <div style={{ width: '100%', minWidth: 0 }}>{children}</div>
        <DialogPrimitive.Close className="absolute right-4 top-4 rounded-sm opacity-70 ring-offset-surface transition-opacity hover:opacity-100 focus:outline-none focus:ring-2 focus:ring-line-stronger focus:ring-offset-2 disabled:pointer-events-none data-[state=open]:bg-surface-muted data-[state=open]:text-content-tertiary">
          <X className="h-4 w-4" />
          <span className="sr-only">Close</span>
        </DialogPrimitive.Close>
      </DialogPrimitive.Content>
    </DialogPortal>
  )
);
DefaultDialogContent.displayName = DialogPrimitive.Content.displayName;

// Always left-aligned. A responsive `text-center sm:text-left` pair centered
// titles whenever a stylesheet loaded later also defined `.text-center`.
const DefaultDialogHeader = React.forwardRef(({ className, ...props }, ref) => (
  <div
    ref={ref}
    className={cn('flex flex-col space-y-1.5 text-left', className)}
    {...props}
  />
));
DefaultDialogHeader.displayName = 'DialogHeader';

const DefaultDialogFooter = React.forwardRef(({ className, ...props }, ref) => (
  <div
    ref={ref}
    className={cn(
      'flex flex-col-reverse sm:flex-row sm:justify-end sm:space-x-2',
      className
    )}
    {...props}
  />
));
DefaultDialogFooter.displayName = 'DialogFooter';

const DefaultDialogTitle = React.forwardRef(({ className, ...props }, ref) => (
  <DialogPrimitive.Title
    ref={ref}
    className={cn(
      'text-lg font-semibold leading-none tracking-tight',
      className
    )}
    {...props}
  />
));
DefaultDialogTitle.displayName = DialogPrimitive.Title.displayName;

const DefaultDialogDescription = React.forwardRef(
  ({ className, ...props }, ref) => (
    <DialogPrimitive.Description
      ref={ref}
      className={cn('text-sm text-content-tertiary', className)}
      {...props}
    />
  )
);
DefaultDialogDescription.displayName = DialogPrimitive.Description.displayName;

const DialogContent = withPluginSlot(
  DIALOG_SLOTS.content,
  DefaultDialogContent
);
const DialogHeader = withPluginSlot(DIALOG_SLOTS.header, DefaultDialogHeader);
const DialogFooter = withPluginSlot(DIALOG_SLOTS.footer, DefaultDialogFooter);
const DialogTitle = withPluginSlot(DIALOG_SLOTS.title, DefaultDialogTitle);
const DialogDescription = withPluginSlot(
  DIALOG_SLOTS.description,
  DefaultDialogDescription
);

export {
  Dialog,
  DialogPortal,
  DialogOverlay,
  DialogTrigger,
  DialogClose,
  DialogContent,
  DialogHeader,
  DialogFooter,
  DialogTitle,
  DialogDescription,
};
