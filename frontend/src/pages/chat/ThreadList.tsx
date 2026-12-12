/**
 * The thread sidebar: start a new thread, resume an old one, rename in place.
 */

import { useEffect, useRef, useState, type ReactElement } from 'react';

import type { ChatThread } from '../../api/chat';
import { Button, Spinner } from '../../vendor/webbpulse-ui/src';
import { formatRelative } from './format';
import { Icon } from './icons';

/** Props for {@link ThreadList}. */
export interface ThreadListProps {
  /** The threads, newest first, or null while loading. */
  threads: readonly ChatThread[] | null;
  /** Why the list could not be read, or null. */
  error: string | null;
  /** The open thread, or null for a new one. */
  selectedId: string | null;
  /** Opens a thread. */
  onSelect: (threadId: string) => void;
  /** Starts a new thread. */
  onNew: () => void;
  /** Renames a thread; resolves once saved. */
  onRename: (threadId: string, title: string) => Promise<void>;
}

/** Props for {@link ThreadRow}. */
interface ThreadRowProps {
  thread: ChatThread;
  selected: boolean;
  now: number;
  onSelect: (threadId: string) => void;
  onRename: (threadId: string, title: string) => Promise<void>;
}

/**
 * One thread in the list, which turns into a title field while renaming.
 *
 * @param props - The thread and its callbacks.
 * @returns The row.
 */
function ThreadRow({ thread, selected, now, onSelect, onRename }: ThreadRowProps): ReactElement {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(thread.title);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (editing) {
      input.current?.select();
    }
  }, [editing]);

  const begin = (): void => {
    setDraft(thread.title);
    setError(null);
    setEditing(true);
  };

  const save = (): void => {
    if (saving) {
      return;
    }
    const title = draft.trim();
    if (title === '' || title === thread.title) {
      setEditing(false);
      return;
    }
    setSaving(true);
    onRename(thread.id, title)
      .then(() => {
        setEditing(false);
      })
      .catch((failure: unknown) => {
        setError(failure instanceof Error ? failure.message : 'The thread could not be renamed.');
      })
      .finally(() => {
        setSaving(false);
      });
  };

  if (editing) {
    return (
      <li className="chat-thread" data-editing="true">
        <form
          onSubmit={(event) => {
            event.preventDefault();
            save();
          }}
        >
          <label htmlFor={`rename-${thread.id}`} className="wp-sr-only">
            Thread title
          </label>
          <input
            id={`rename-${thread.id}`}
            ref={input}
            value={draft}
            disabled={saving}
            maxLength={200}
            onChange={(event) => {
              setDraft(event.target.value);
            }}
            onBlur={save}
            onKeyDown={(event) => {
              if (event.key === 'Escape') {
                event.preventDefault();
                setEditing(false);
              }
            }}
          />
        </form>
        {error === null ? null : (
          <p className="chat-thread-error" role="alert">
            {error}
          </p>
        )}
      </li>
    );
  }

  return (
    <li className="chat-thread" aria-current={selected ? 'true' : undefined}>
      <button
        type="button"
        className="chat-thread-open"
        onClick={() => {
          onSelect(thread.id);
        }}
        onDoubleClick={begin}
      >
        <span className="chat-thread-title">{thread.title}</span>
        <span className="chat-thread-time">{formatRelative(thread.updated_at, now)}</span>
        {thread.last_message_preview === null ? null : (
          <span className="chat-thread-preview">{thread.last_message_preview}</span>
        )}
      </button>
      <button
        type="button"
        className="chat-thread-rename"
        aria-label={`Rename ${thread.title}`}
        onClick={begin}
      >
        <Icon name="pencil" size={13} />
      </button>
    </li>
  );
}

/**
 * Renders the thread sidebar.
 *
 * @param props - The threads, the selection and the callbacks.
 * @returns The sidebar.
 */
export function ThreadList({
  threads,
  error,
  selectedId,
  onSelect,
  onNew,
  onRename,
}: ThreadListProps): ReactElement {
  const now = Date.now();
  return (
    <nav className="chat-sidebar" aria-label="Threads">
      <div className="chat-sidebar-head">
        <span className="chat-sidebar-title">Threads</span>
        <Button
          variant={selectedId === null ? 'secondary' : 'ghost'}
          size="sm"
          onClick={onNew}
          aria-keyshortcuts="Alt+N"
        >
          <Icon name="plus" size={14} />
          New thread
        </Button>
      </div>
      {error === null ? null : (
        <p className="chat-sidebar-error" role="alert">
          {error}
        </p>
      )}
      {threads === null && error === null ? (
        <Spinner size="sm" label="Loading threads" showLabel className="chat-sidebar-loading" />
      ) : null}
      {threads !== null && threads.length === 0 ? (
        <p className="chat-sidebar-empty">No threads yet. Your first message starts one.</p>
      ) : null}
      <ul className="chat-thread-list">
        {(threads ?? []).map((thread) => (
          <ThreadRow
            key={thread.id}
            thread={thread}
            selected={thread.id === selectedId}
            now={now}
            onSelect={onSelect}
            onRename={onRename}
          />
        ))}
      </ul>
    </nav>
  );
}
