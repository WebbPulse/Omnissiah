/**
 * The form that records a constraint: a release freeze on a repository's
 * branch, or a tie that ships several pull requests in one release.
 */

import { useState, type FormEvent, type ReactElement } from 'react';

import { Button } from '../../vendor/webbpulse-ui/src';
import type { NewConstraint } from '../../api/constraints';

/** Props for {@link ConstraintForm}. */
export interface ConstraintFormProps {
  /** Whether a write is in flight. */
  busy: boolean;
  /** Records the constraint; resolves true once it lands. */
  onAdd: (constraint: NewConstraint) => Promise<boolean>;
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
 * Renders the form.
 *
 * @param props - The form's props.
 * @returns The form.
 */
export function ConstraintForm({ busy, onAdd }: ConstraintFormProps): ReactElement {
  const [kind, setKind] = useState<NewConstraint['kind']>('release_freeze');
  const [reason, setReason] = useState('');
  const [repo, setRepo] = useState('');
  const [branch, setBranch] = useState('');
  const [until, setUntil] = useState('');
  const [members, setMembers] = useState('');

  /**
   * Sends the form, clearing it once the constraint lands.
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
    if (await onAdd(constraint)) {
      setReason('');
      setRepo('');
      setBranch('');
      setUntil('');
      setMembers('');
    }
  }

  return (
    <form
      aria-label="Add a constraint"
      className="constraints-form"
      onSubmit={(event) => {
        void submit(event);
      }}
    >
      <label>
        Kind
        <select
          value={kind}
          onChange={(event) => {
            setKind(event.target.value === 'same_release' ? 'same_release' : 'release_freeze');
          }}
        >
          <option value="release_freeze">Release freeze</option>
          <option value="same_release">Same release</option>
        </select>
      </label>
      {kind === 'release_freeze' ? (
        <>
          <label>
            Repository
            <input
              required
              placeholder="owner/name"
              value={repo}
              onChange={(event) => {
                setRepo(event.target.value);
              }}
            />
          </label>
          <label>
            Branch
            <input
              placeholder="Every branch when blank"
              value={branch}
              onChange={(event) => {
                setBranch(event.target.value);
              }}
            />
          </label>
          <label>
            Until
            <input
              type="datetime-local"
              value={until}
              onChange={(event) => {
                setUntil(event.target.value);
              }}
            />
          </label>
        </>
      ) : (
        <label>
          Pull requests
          <textarea
            required
            placeholder="owner/name#12, owner/name#13"
            value={members}
            onChange={(event) => {
              setMembers(event.target.value);
            }}
          />
        </label>
      )}
      <label>
        Reason
        <input
          required
          value={reason}
          onChange={(event) => {
            setReason(event.target.value);
          }}
        />
      </label>
      <div>
        <Button type="submit" disabled={busy}>
          Add constraint
        </Button>
      </div>
    </form>
  );
}
