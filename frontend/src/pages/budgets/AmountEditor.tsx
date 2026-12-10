/**
 * An inline form that edits one budget amount in US dollars, checking it
 * before anything is sent.
 */

import { useId, useState, type FormEvent, type ReactElement } from 'react';

import { Button } from '../../vendor/webbpulse-ui/src';
import { parseUsdInput } from './format';

/** Props for {@link AmountEditor}. */
export interface AmountEditorProps {
  /** The accessible name of the amount field. */
  label: string;
  /** The amount to start from, or null for an empty field. */
  initial: number | null;
  /** Whether a write is in flight. */
  busy: boolean;
  /** Called with a valid amount; resolves true once it is saved. */
  onSave: (usd: number) => Promise<boolean>;
  /** Called to close the editor without saving. */
  onCancel: () => void;
}

/**
 * Renders the amount editor.
 *
 * @param props - The editor's props.
 * @returns The editor.
 */
export function AmountEditor({
  label,
  initial,
  busy,
  onSave,
  onCancel,
}: AmountEditorProps): ReactElement {
  const [text, setText] = useState(initial === null ? '' : String(initial));
  const [problem, setProblem] = useState<string | null>(null);
  const problemId = useId();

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
    void onSave(parsed.usd).then((saved) => {
      if (saved) {
        onCancel();
      }
    });
  }

  return (
    <form className="budgets-editor" onSubmit={submit} noValidate>
      <span aria-hidden="true">$</span>
      <input
        type="number"
        inputMode="decimal"
        min="0.01"
        step="0.01"
        aria-label={label}
        aria-invalid={problem !== null}
        aria-describedby={problem === null ? undefined : problemId}
        value={text}
        disabled={busy}
        onChange={(event) => {
          setText(event.target.value);
        }}
      />
      <Button type="submit" size="sm" loading={busy}>
        Save
      </Button>
      <Button variant="outline" size="sm" disabled={busy} onClick={onCancel}>
        Cancel
      </Button>
      {problem === null ? null : (
        <p id={problemId} role="alert" className="budgets-error">
          {problem}
        </p>
      )}
    </form>
  );
}
