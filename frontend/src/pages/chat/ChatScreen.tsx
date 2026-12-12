/**
 * The chat screen: threads on the left, the conversation with Omnissiah in the
 * middle, and an optional panel showing who it can consult.
 */

import { useCallback, useEffect, useState, type ReactElement } from 'react';

import type { ChatApi, SmeNode } from '../../api/chat';
import { Spinner } from '../../vendor/webbpulse-ui/src';
import { Composer } from './Composer';
import { Conversation } from './Conversation';
import { titleFrom } from './format';
import { Icon } from './icons';
import { SmeTreePanel } from './SmeTreePanel';
import { ThreadList } from './ThreadList';
import { activeTurn } from './transcript';
import { noticeFrom, useThreadSession, type Notice } from './useThreadSession';
import { useThreads } from './useThreads';
import { useTree } from './useTree';

const THREAD_PARAM = 'thread';

const LOCKED_STATUSES: ReadonlySet<number> = new Set([409, 423]);

/** Props for {@link ChatScreen}. */
export interface ChatScreenProps {
  /** The chat client. */
  api: ChatApi;
  /** The name the assistant speaks under. */
  assistantName: string;
  /** How often the tree is re-read, in milliseconds. */
  treePollMs?: number;
}

/**
 * Reads the thread named in the address bar.
 *
 * @returns The thread id, or null.
 */
function threadFromLocation(): string | null {
  if (typeof window === 'undefined') {
    return null;
  }
  const value = new URLSearchParams(window.location.search).get(THREAD_PARAM);
  return value === null || value === '' ? null : value;
}

/**
 * Writes the open thread into the address bar without adding a history entry.
 *
 * @param threadId - The thread, or null to clear it.
 */
function writeLocation(threadId: string | null): void {
  const url = new URL(window.location.href);
  if (threadId === null) {
    url.searchParams.delete(THREAD_PARAM);
  } else {
    url.searchParams.set(THREAD_PARAM, threadId);
  }
  window.history.replaceState(window.history.state, '', url);
}

/**
 * Explains why the composer is locked, from the top of the tree.
 *
 * @param tree - The tree, or null before it is read.
 * @param name - The assistant's name.
 * @returns The explanation, or null when sending is possible.
 */
function lockReason(tree: SmeNode | null, name: string): string | null {
  if (tree === null || tree.state === 'active') {
    return null;
  }
  const because = tree.state_reason === null ? '' : ` Reason: ${tree.state_reason}`;
  const what =
    tree.state === 'paused'
      ? `${name} is paused, so it cannot take new messages. Resume it from Agents to continue.`
      : `${name} has been stopped and cannot take new messages until it is started again.`;
  return `${what}${because}`;
}

/** Props for {@link NoticeBanner}. */
interface NoticeBannerProps {
  notice: Notice;
  onDismiss: () => void;
}

/**
 * Renders a problem above the composer.
 *
 * @param props - The notice and its dismiss callback.
 * @returns The banner.
 */
function NoticeBanner({ notice, onDismiss }: NoticeBannerProps): ReactElement {
  return (
    <div className="chat-notice" role="alert">
      <Icon name="alert" size={16} />
      <div className="chat-notice-text">
        <p className="chat-notice-title">
          {notice.title}
          {notice.status === null ? null : (
            <span className="chat-notice-status">{notice.status}</span>
          )}
        </p>
        {notice.detail === null ? null : <p className="chat-notice-detail">{notice.detail}</p>}
      </div>
      <button type="button" className="chat-icon-button" aria-label="Dismiss" onClick={onDismiss}>
        <Icon name="plus" size={14} className="chat-dismiss" />
      </button>
    </div>
  );
}

/**
 * Renders the chat screen.
 *
 * @param props - The client, the assistant's name and the tree polling interval.
 * @returns The screen.
 */
export function ChatScreen({ api, assistantName, treePollMs }: ChatScreenProps): ReactElement {
  const threads = useThreads(api);
  const tree = useTree(api, treePollMs);
  const [threadId, setThreadId] = useState<string | null>(threadFromLocation);
  const [draft, setDraft] = useState('');
  const [treeOpen, setTreeOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [createNotice, setCreateNotice] = useState<Notice | null>(null);
  const [firstMessage, setFirstMessage] = useState<{ threadId: string; text: string } | null>(
    null,
  );
  const refreshThreads = threads.refresh;
  const refreshTree = tree.refresh;

  const onRefused = useCallback(
    (text: string, status: number | null): void => {
      setDraft((current) => (current === '' ? text : current));
      if (status !== null && LOCKED_STATUSES.has(status)) {
        refreshTree();
      }
    },
    [refreshTree],
  );

  const session = useThreadSession(api, threadId, {
    onTurnEnded: refreshThreads,
    onRefused,
  });
  const submit = session.submit;
  const stop = session.stop;

  useEffect(() => {
    if (firstMessage !== null && firstMessage.threadId === threadId) {
      submit(firstMessage.text);
      setFirstMessage(null);
    }
  }, [firstMessage, threadId, submit]);

  useEffect(() => {
    writeLocation(threadId);
  }, [threadId]);

  const running = activeTurn(session.transcript) !== undefined;
  const lockedReason = lockReason(tree.tree, assistantName);

  const openThread = useCallback((next: string | null): void => {
    setThreadId(next);
    setCreateNotice(null);
    setDraft('');
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent): void => {
      if (event.key === 'Escape' && running && !event.defaultPrevented) {
        event.preventDefault();
        stop();
      } else if (event.altKey && (event.key === 'n' || event.code === 'KeyN')) {
        event.preventDefault();
        openThread(null);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('keydown', onKey);
    };
  }, [running, stop, openThread]);

  const send = (text: string): void => {
    if (creating) {
      return;
    }
    setDraft('');
    setCreateNotice(null);
    if (threadId !== null) {
      submit(text);
      return;
    }
    setCreating(true);
    api
      .createThread(titleFrom(text))
      .then((created) => {
        threads.upsert(created);
        setFirstMessage({ threadId: created.id, text });
        setThreadId(created.id);
      })
      .catch((failure: unknown) => {
        setDraft(text);
        setCreateNotice(noticeFrom(failure, 'The thread could not be started.'));
      })
      .finally(() => {
        setCreating(false);
      });
  };

  const rename = async (id: string, title: string): Promise<void> => {
    threads.upsert(await api.renameThread(id, title));
  };

  const current = threads.threads?.find((thread) => thread.id === threadId) ?? null;
  const title = threadId === null ? 'New thread' : (current?.title ?? 'Thread');
  const notice = createNotice ?? session.notice;
  const turns = session.transcript.turns;
  const empty = turns.length === 0 && !session.loading;

  return (
    <div className="chat-screen" data-tree={treeOpen}>
      <h2 className="wp-sr-only">Chat</h2>
      <ThreadList
        threads={threads.threads}
        error={threads.error}
        selectedId={threadId}
        onSelect={openThread}
        onNew={() => {
          openThread(null);
        }}
        onRename={rename}
      />
      <section className="chat-main" aria-label={title}>
        <header className="chat-main-head">
          <h3 className="chat-title">{title}</h3>
          {session.status === 'reconnecting' ? (
            <span className="chat-stream" role="status">
              <Spinner size="sm" label="Reconnecting" />
              Reconnecting…
            </span>
          ) : null}
          <button
            type="button"
            className="chat-icon-button chat-tree-button"
            aria-pressed={treeOpen}
            aria-label={treeOpen ? 'Hide experts' : 'Show experts'}
            title={treeOpen ? 'Hide experts' : 'Show experts'}
            onClick={() => {
              setTreeOpen((open) => !open);
            }}
          >
            <Icon name="tree" size={16} />
          </button>
        </header>
        {session.loadError === null ? null : (
          <p className="chat-load-error" role="alert">
            {session.loadError}
          </p>
        )}
        {session.loading && turns.length === 0 ? (
          <div className="chat-empty">
            <Spinner size="md" label="Loading the conversation" showLabel />
          </div>
        ) : null}
        {empty ? (
          <div className="chat-empty">
            <span className="chat-empty-mark" aria-hidden="true">
              {assistantName.charAt(0)}
            </span>
            <p className="chat-empty-title">What should we work on?</p>
            <p className="chat-empty-text">
              Ask {assistantName} anything. It brings in the right experts and shows you what they
              did.
            </p>
          </div>
        ) : null}
        {turns.length === 0 ? null : (
          <Conversation turns={turns} assistantName={assistantName} threadId={threadId} />
        )}
        <div className="chat-dock">
          {notice === null ? null : (
            <NoticeBanner
              notice={notice}
              onDismiss={() => {
                setCreateNotice(null);
                session.dismissNotice();
              }}
            />
          )}
          <Composer
            value={draft}
            onChange={setDraft}
            onSend={send}
            onStop={stop}
            running={running}
            lockedReason={lockedReason}
            placeholder={`Message ${assistantName}`}
          />
        </div>
      </section>
      {treeOpen ? (
        <SmeTreePanel
          tree={tree.tree}
          error={tree.error}
          assistantName={assistantName}
          onClose={() => {
            setTreeOpen(false);
          }}
        />
      ) : null}
    </div>
  );
}
