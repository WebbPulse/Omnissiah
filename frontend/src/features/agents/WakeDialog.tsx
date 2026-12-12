/**
 * The dialog that queues a wake for an agent, with an optional note its next turn reads.
 */

import { useState, type FormEvent, type ReactElement } from 'react';

import type { Agent } from '../../api/agents';
import { Button, Dialog, Field, Textarea } from '../../vendor/webbpulse-ui/src';

/** Props for {@link WakeDialog}. */
export interface WakeDialogProps {
  /** The agent to wake, or null while the dialog is closed. */
  agent: Agent | null;
  /** Closes the dialog. */
  onClose: () => void;
  /** Queues the wake; resolves true once the server accepts it. */
  onWake: (agent: Agent, note: string) => Promise<boolean>;
}

/**
 * Asks for an optional note and queues a wake for the agent.
 *
 * @param props - The agent and what to do with the note.
 * @returns The dialog.
 */
export function WakeDialog({ agent, onClose, onWake }: WakeDialogProps): ReactElement {
  const [note, setNote] = useState('');
  const [sending, setSending] = useState(false);

  const close = (): void => {
    setNote('');
    onClose();
  };

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    if (agent === null) {
      return;
    }
    setSending(true);
    void onWake(agent, note).then((queued) => {
      setSending(false);
      if (queued) {
        close();
      }
    });
  };

  return (
    <Dialog
      open={agent !== null}
      onOpenChange={(open) => {
        if (!open) {
          close();
        }
      }}
      title={agent === null ? 'Wake agent' : `Wake ${agent.name}`}
      description="Queues an event so the agent takes a turn as soon as it can."
      footer={
        <>
          <Button variant="ghost" onClick={close}>
            Cancel
          </Button>
          <Button type="submit" form="wake-agent" loading={sending}>
            Wake
          </Button>
        </>
      }
    >
      <form id="wake-agent" onSubmit={submit}>
        <Field label="Note" hint="Optional. The agent reads it at the start of its turn.">
          {(control) => (
            <Textarea
              {...control}
              rows={4}
              value={note}
              onChange={(event) => {
                setNote(event.target.value);
              }}
            />
          )}
        </Field>
      </form>
    </Dialog>
  );
}
