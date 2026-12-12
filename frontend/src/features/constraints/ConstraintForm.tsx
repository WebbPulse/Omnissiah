/**
 * The form that records a constraint: a release freeze on a repository's
 * branch, or a tie that ships several pull requests in one release.
 */

import { useState, type FormEvent, type ReactElement } from 'react';

import type { NewConstraint } from '../../api/constraints';
import { Button, Field, Input, Select, Textarea } from '../../vendor/webbpulse-ui/src';

const KINDS = [
  { value: 'release_freeze', label: 'Release freeze' },
  { value: 'same_release', label: 'Same release' },
] as const;

/** Props for {@link ConstraintForm}. */
export interface ConstraintFormProps {
  /** Whether a write is in flight. */
  busy: boolean;
  /** Records the constraint; resolves to the server's refusal, or null once it lands. */
  onAdd: (constraint: NewConstraint) => Promise<string | null>;
  /** Closes the form without recording anything. */
  onClose: () => void;
}

/**
 * Splits a members field into pull request references.
 *
 * @param text - The field, one reference per line or comma separated.
 * @returns The references, trimmed, without blanks.
 */
function splitMembers(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((member) => member.trim())
    .filter((member) => member.length > 0);
}

/**
 * Renders the form. It closes itself once the constraint lands and shows the
 * server's refusal otherwise.
 *
 * @param props - The form's props.
 * @returns The form.
 */
export function ConstraintForm({ busy, onAdd, onClose }: ConstraintFormProps): ReactElement {
  const [kind, setKind] = useState<NewConstraint['kind']>('release_freeze');
  const [reason, setReason] = useState('');
  const [repo, setRepo] = useState('');
  const [branch, setBranch] = useState('');
  const [until, setUntil] = useState('');
  const [members, setMembers] = useState('');
  const [problem, setProblem] = useState<string | null>(null);

  /**
   * Sends the form, closing it once the constraint lands.
   *
   * @param event - The submit event.
   */
  async function submit(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const constraint: NewConstraint =
      kind === 'release_freeze'
        ? {
            kind,
            reason: reason.trim(),
            repo: repo.trim(),
            branch: branch.trim() === '' ? null : branch.trim(),
            until: until === '' ? null : new Date(until).toISOString(),
            members: [],
          }
        : { kind, reason: reason.trim(), members: splitMembers(members) };
    setProblem(null);
    const refusal = await onAdd(constraint);
    if (refusal === null) {
      onClose();
      return;
    }
    setProblem(refusal);
  }

  return (
    <form
      aria-label="Add a constraint"
      className="flex flex-col gap-4"
      onSubmit={(event) => {
        void submit(event);
      }}
    >
      <Field label="Kind">
        {(control) => (
          <Select
            {...control}
            options={KINDS}
            value={kind}
            disabled={busy}
            onValueChange={(value) => {
              setKind(value === 'same_release' ? 'same_release' : 'release_freeze');
            }}
          />
        )}
      </Field>
      {kind === 'release_freeze' ? (
        <>
          <Field label="Repository" hint="As owner/name." required>
            {(control) => (
              <Input
                {...control}
                required
                autoFocus
                placeholder="owner/name"
                value={repo}
                disabled={busy}
                onChange={(event) => {
                  setRepo(event.target.value);
                }}
              />
            )}
          </Field>
          <Field label="Branch" hint="Leave blank to freeze every branch.">
            {(control) => (
              <Input
                {...control}
                value={branch}
                disabled={busy}
                onChange={(event) => {
                  setBranch(event.target.value);
                }}
              />
            )}
          </Field>
          <Field label="Until" hint="Leave blank to hold until someone lifts it.">
            {(control) => (
              <Input
                {...control}
                type="datetime-local"
                value={until}
                disabled={busy}
                onChange={(event) => {
                  setUntil(event.target.value);
                }}
              />
            )}
          </Field>
        </>
      ) : (
        <Field label="Pull requests" hint="One per line or comma separated." required>
          {(control) => (
            <Textarea
              {...control}
              required
              autoFocus
              placeholder="owner/name#12, owner/name#13"
              value={members}
              disabled={busy}
              onChange={(event) => {
                setMembers(event.target.value);
              }}
            />
          )}
        </Field>
      )}
      <Field label="Reason" required>
        {(control) => (
          <Input
            {...control}
            required
            value={reason}
            disabled={busy}
            onChange={(event) => {
              setReason(event.target.value);
            }}
          />
        )}
      </Field>
      {problem === null ? null : (
        <p role="alert" className="text-sm text-danger">
          {problem}
        </p>
      )}
      <div className="flex justify-end gap-2">
        <Button type="button" variant="outline" disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        <Button type="submit" loading={busy}>
          Add constraint
        </Button>
      </div>
    </form>
  );
}
