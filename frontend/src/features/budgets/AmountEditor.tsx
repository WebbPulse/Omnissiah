/**
 * A form that edits one budget amount in US dollars, checking it before
 * anything is sent and showing the server's refusal when there is one.
 */

import { useState, type FormEvent, type ReactElement } from 'react';

import { Button, Field, Input } from '../../vendor/webbpulse-ui/src';
import { parseUsdInput } from './format';

/** Props for {@link AmountEditor}. */
export interface AmountEditorProps {
  /** The amount field's label. */
  label: string;
  /** A sentence under the field. */
  hint?: string;
  /** The amount to start from, or null for an empty field. */
  initial: number | null;
  /** Whether a write is in flight. */
  busy: boolean;
  /** Called with a valid amount; resolves to the server's refusal, or null once it is saved. */
  onSave: (usd: number) => Promise<string | null>;
  /** Called to close the editor, after a save or without one. */
  onClose: () => void;
}

/**
 * Renders the amount editor.
 *
 * @param props - The editor's props.
 * @returns The editor.
 */
export function AmountEditor({
  label,
  hint,
  initial,
  busy,
  onSave,
  onClose,
}: AmountEditorProps): ReactElement {
  const [text, setText] = useState(initial === null ? '' : String(initial));
  const [problem, setProblem] = useState<string | null>(null);

  /**
   * Checks the amount and saves it, closing the editor once it lands.
   *
   * @param event - The form's submit event.
   */
  function submit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const parsed = parseUsdInput(text);
    if (!parsed.ok) {
      setProblem(parsed.problem);
      return;
    }
    setProblem(null);
    void onSave(parsed.usd).then((refusal) => {
      if (refusal === null) {
        onClose();
        return;
      }
      setProblem(refusal);
    });
  }

  return (
    <form className="flex flex-col gap-4" onSubmit={submit} noValidate>
      <Field label={label} hint={hint} error={problem}>
        {(control) => (
          <div className="flex items-center gap-2">
            <span aria-hidden="true" className="text-text-muted">
              $
            </span>
            <Input
              {...control}
              type="number"
              inputMode="decimal"
              min="0.01"
              step="0.01"
              autoFocus
              value={text}
              disabled={busy}
              onChange={(event) => {
                setText(event.target.value);
              }}
            />
          </div>
        )}
      </Field>
      <div className="flex justify-end gap-2">
        <Button type="button" variant="outline" disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        <Button type="submit" loading={busy}>
          Save
        </Button>
      </div>
    </form>
  );
}
