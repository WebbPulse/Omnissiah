/**
 * The chat screen: one conversation with the assistant, centred at a reading
 * measure, with the running turn's bar above the composer and, on request, the
 * delegation inspector in the shell's right-hand column.
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactElement,
} from 'react';
import { FiAlertCircle, FiEdit2, FiSidebar, FiSquare, FiX } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import type { ChatApi, ChatThread, SmeNode } from '../../api/chat';
import { paths } from '../../app/paths';
import { describeError } from '../../data/apiQuery';
import { useAgentsQuery, useThreadsQuery, useTreeQuery } from '../../data/queries';
import { queryKeys } from '../../data/queryKeys';
import { useRegisterCommands, type PaletteCommand } from '../../shell/commands';
import { Inspector } from '../../shell/ShellPortals';
import { useBreadcrumbs } from '../../shell/shellSlots';
import { useShortcut } from '../../shell/shortcuts/context';
import { Logo } from '../../ui';
import { invalidateQueries } from '../../vendor/webbpulse-api-client/src';
import { Button, Spinner } from '../../vendor/webbpulse-ui/src';
import { Composer, COMPOSER_INPUT_ID } from './Composer';
import { Conversation } from './Conversation';
import { DelegationInspector } from './DelegationInspector';
import { titleFrom } from './format';
import { activeTurn, isWorking, type TurnView } from './transcript';
import { TurnBar } from './TurnItem';
import { noticeFrom, useThreadSession, type Notice } from './useThreadSession';
import { useThreads } from './useThreads';

const LOCKED_STATUSES: ReadonlySet<number> = new Set([423]);

/** Props for {@link ChatScreen}. */
export interface ChatScreenProps {
  /** The chat client. */
  api: ChatApi;
  /** The name the assistant speaks under. */
  assistantName: string;
  /** The open thread, or null for a new conversation. */
  threadId: string | null;
  /** Called with the thread to open, or null to start a new conversation. */
  onThreadChange: (threadId: string | null) => void;
  /** Whether the delegation inspector is open. */
  inspectOpen: boolean;
  /** Called to open or close the delegation inspector. */
  onInspectChange: (open: boolean) => void;
  /** A turn to scroll to and highlight, or null. */
  focusTurnId?: string | null;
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

/**
 * The title shown for the open conversation.
 *
 * @param threadId - The open thread, or null for a new conversation.
 * @param thread - The thread as listed, or null before the list is read.
 * @returns The title.
 */
function threadTitle(threadId: string | null, thread: ChatThread | null): string {
  if (threadId === null) {
    return 'New conversation';
  }
  if (thread === null) {
    return 'Conversation';
  }
  return thread.title === '' ? 'Untitled conversation' : thread.title;
}

/**
 * Whether a notice is about a spending limit.
 *
 * @param notice - The notice.
 * @returns True when its title or detail mentions a budget.
 */
function isBudgetNotice(notice: Notice): boolean {
  return /budget/i.test(`${notice.title} ${notice.detail ?? ''}`);
}

/** Props for {@link NoticeBanner}. */
interface NoticeBannerProps {
  notice: Notice;
  assistantName: string;
  onRetry: () => void;
  onDismiss: () => void;
}

/**
 * Renders a problem above the composer, with the action that resolves it.
 *
 * @param props - The notice, the assistant's name, and the retry and dismiss callbacks.
 * @returns The banner.
 */
function NoticeBanner({
  notice,
  assistantName,
  onRetry,
  onDismiss,
}: NoticeBannerProps): ReactElement {
  const budget = isBudgetNotice(notice);
  let action: ReactElement | null = null;
  if (budget) {
    action = (
      <Link to={paths.budgets()} className="font-medium text-accent no-underline hover:underline">
        Review budgets
      </Link>
    );
  } else if (notice.status === 423) {
    action = <span>Wait until {assistantName} is running again, then send again.</span>;
  } else if (notice.status === 503) {
    action = (
      <Button variant="secondary" size="sm" onClick={onRetry}>
        Retry
      </Button>
    );
  }
  return (
    <div
      role="alert"
      className="flex items-start gap-2.5 rounded-md border border-danger/40 bg-danger/5 px-3 py-2 text-sm"
    >
      <FiAlertCircle aria-hidden className="mt-0.5 size-4 shrink-0 text-danger" />
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <p className="m-0 font-medium text-text">
          {notice.title}
          {notice.status === null ? null : (
            <span className="ml-2 font-mono text-2xs text-text-faint">{notice.status}</span>
          )}
        </p>
        {notice.detail === null ? null : <p className="m-0 text-text-muted">{notice.detail}</p>}
        {action === null ? null : (
          <div className="flex items-center gap-2 text-xs text-text-muted">{action}</div>
        )}
      </div>
      <Button variant="ghost" size="icon" aria-label="Dismiss" onClick={onDismiss}>
        <FiX aria-hidden />
      </Button>
    </div>
  );
}

/** Props for {@link ThreadTitle}. */
interface ThreadTitleProps {
  title: string;
  canRename: boolean;
  editing: boolean;
  onEditingChange: (editing: boolean) => void;
  onRename: (title: string) => void;
}

/**
 * The conversation's title, renamed in place.
 *
 * @param props - The title, whether it can be renamed, the editing state and the callbacks.
 * @returns The heading or the title field.
 */
function ThreadTitle({
  title,
  canRename,
  editing,
  onEditingChange,
  onRename,
}: ThreadTitleProps): ReactElement {
  const [value, setValue] = useState(title);

  useEffect(() => {
    if (editing) {
      setValue(title);
    }
  }, [editing, title]);

  const commit = (): void => {
    const next = value.trim();
    onEditingChange(false);
    if (next !== '' && next !== title) {
      onRename(next);
    }
  };

  const onKeyDown = (event: ReactKeyboardEvent<HTMLInputElement>): void => {
    if (event.key === 'Enter') {
      event.preventDefault();
      commit();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      onEditingChange(false);
    }
  };

  if (editing) {
    return (
      <input
        aria-label="Thread title"
        value={value}
        autoFocus
        maxLength={200}
        onChange={(event) => {
          setValue(event.target.value);
        }}
        onKeyDown={onKeyDown}
        onBlur={commit}
        className="h-7 min-w-0 flex-1 rounded-sm border border-line-strong bg-surface px-2 text-sm font-medium text-text outline-none focus-visible:border-focus"
      />
    );
  }
  return (
    <div className="flex min-w-0 items-center gap-1">
      <h2 className="m-0 truncate text-sm font-medium text-text" title={title}>
        {title}
      </h2>
      {canRename ? (
        <Button
          variant="ghost"
          size="icon"
          aria-label={`Rename ${title}`}
          onClick={() => {
            onEditingChange(true);
          }}
        >
          <FiEdit2 aria-hidden className="size-3.5" />
        </Button>
      ) : null}
    </div>
  );
}

/**
 * Picks the more recently updated of two copies of a thread, so a rename made
 * elsewhere shows here.
 *
 * @param first - One copy, if any.
 * @param second - The other copy, if any.
 * @returns The newer copy, or null when there is neither.
 */
function newer(first: ChatThread | undefined, second: ChatThread | undefined): ChatThread | null {
  if (first === undefined || second === undefined) {
    return first ?? second ?? null;
  }
  return Date.parse(second.updated_at) > Date.parse(first.updated_at) ? second : first;
}

/**
 * Renders the chat screen.
 *
 * @param props - The client, the assistant's name, the thread, the inspector and a linked turn.
 * @returns The screen.
 */
export function ChatScreen({
  api,
  assistantName,
  threadId,
  onThreadChange,
  inspectOpen,
  onInspectChange,
  focusTurnId = null,
}: ChatScreenProps): ReactElement {
  const threads = useThreads(api);
  const listed = useThreadsQuery();
  const tree = useTreeQuery();
  const agents = useAgentsQuery({ enabled: inspectOpen });
  const [draft, setDraft] = useState('');
  const [creating, setCreating] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [localNotice, setLocalNotice] = useState<Notice | null>(null);
  const [firstMessage, setFirstMessage] = useState<{ threadId: string; text: string } | null>(null);
  const refreshThreads = threads.refresh;
  const refetchTree = tree.refetch;

  const onTurnEnded = useCallback((): void => {
    refreshThreads();
    invalidateQueries(queryKeys.threads);
  }, [refreshThreads]);

  const onRefused = useCallback(
    (text: string, status: number | null): void => {
      setDraft((current) => (current === '' ? text : current));
      if (status !== null && LOCKED_STATUSES.has(status)) {
        void refetchTree();
      }
    },
    [refetchTree],
  );

  const session = useThreadSession(api, threadId, { onTurnEnded, onRefused });
  const submit = session.submit;
  const stop = session.stop;
  const cancelQueued = session.cancelQueued;
  const dismissNotice = session.dismissNotice;

  useEffect(() => {
    if (firstMessage !== null && firstMessage.threadId === threadId) {
      submit(firstMessage.text);
      setFirstMessage(null);
    }
  }, [firstMessage, threadId, submit]);

  const running = activeTurn(session.transcript);
  const working = isWorking(session.transcript);
  const lockedReason = lockReason(tree.data, assistantName);

  const openThread = useCallback(
    (next: string | null): void => {
      onThreadChange(next);
      setLocalNotice(null);
      setRenaming(false);
      setDraft('');
    },
    [onThreadChange],
  );

  useEffect(() => {
    const onKey = (event: KeyboardEvent): void => {
      if (event.key === 'Escape' && running !== undefined && !event.defaultPrevented) {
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

  const toggleInspector = useCallback((): void => {
    onInspectChange(!inspectOpen);
  }, [onInspectChange, inspectOpen]);

  useShortcut('mod+i', toggleInspector, { label: 'Show or hide the inspector', scope: 'Chat' });
  useShortcut(
    '/',
    (event) => {
      event.preventDefault();
      document.getElementById(COMPOSER_INPUT_ID)?.focus();
    },
    { label: 'Focus the message field', scope: 'Chat' },
  );

  const send = (text: string): void => {
    if (creating) {
      return;
    }
    setDraft('');
    setLocalNotice(null);
    if (threadId !== null) {
      submit(text);
      return;
    }
    setCreating(true);
    api
      .createThread(titleFrom(text))
      .then((created) => {
        threads.upsert(created);
        invalidateQueries(queryKeys.threads);
        setFirstMessage({ threadId: created.id, text });
        onThreadChange(created.id);
      })
      .catch((failure: unknown) => {
        setDraft(text);
        setLocalNotice(noticeFrom(failure, 'The thread could not be started.'));
      })
      .finally(() => {
        setCreating(false);
      });
  };

  const rename = (title: string): void => {
    if (threadId === null) {
      return;
    }
    api
      .renameThread(threadId, title)
      .then((renamed) => {
        threads.upsert(renamed);
        invalidateQueries(queryKeys.threads);
      })
      .catch((failure: unknown) => {
        setLocalNotice({
          title: 'The thread could not be renamed.',
          detail: describeError(failure),
          status: null,
        });
      });
  };

  const retry = (): void => {
    setLocalNotice(null);
    dismissNotice();
    void refetchTree();
    const text = draft.trim();
    if (text !== '' && lockedReason === null) {
      send(text);
    }
  };

  const current = newer(
    threads.threads?.find((thread) => thread.id === threadId),
    listed.data?.find((thread) => thread.id === threadId),
  );
  const title = threadTitle(threadId, current);
  const notice = localNotice ?? session.notice;
  const turns = session.transcript.turns;
  const queued = session.transcript.queued;
  const hasContent = turns.length > 0 || queued.length > 0;
  const empty = !hasContent && !session.loading;
  const inspectedTurn: TurnView | null =
    turns.find((turn) => turn.turn_id === focusTurnId) ?? turns.at(-1) ?? null;

  const crumbs = useMemo(() => [{ label: title }], [title]);
  useBreadcrumbs(crumbs);

  const commands = useMemo<readonly PaletteCommand[]>(() => {
    const list: PaletteCommand[] = [
      {
        id: 'chat.inspector',
        label: inspectOpen ? 'Hide the inspector' : 'Show the inspector',
        section: 'Conversations',
        shortcut: 'mod+i',
        icon: FiSidebar,
        run: toggleInspector,
      },
    ];
    if (threadId !== null) {
      list.push({
        id: 'chat.rename',
        label: 'Rename this conversation',
        section: 'Conversations',
        icon: FiEdit2,
        run: () => {
          setRenaming(true);
        },
      });
    }
    if (running !== undefined) {
      list.push({
        id: 'chat.stop',
        label: 'Stop the running turn',
        section: 'Conversations',
        shortcut: 'escape',
        icon: FiSquare,
        run: stop,
      });
    }
    return list;
  }, [inspectOpen, toggleInspector, threadId, running, stop]);
  useRegisterCommands(commands);

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <header className="flex h-11 shrink-0 items-center gap-2 border-b border-line px-6">
        <ThreadTitle
          key={threadId ?? 'new'}
          title={title}
          canRename={threadId !== null && current !== null}
          editing={renaming}
          onEditingChange={setRenaming}
          onRename={rename}
        />
        <div className="ml-auto flex items-center gap-2">
          {working ? (
            <span
              role="status"
              aria-label="Running"
              className="flex items-center gap-1.5 rounded-full bg-accent-soft px-2 py-0.5 text-xs font-medium text-accent"
            >
              <Spinner size="xs" decorative />
              Running
            </span>
          ) : null}
          {session.status === 'reconnecting' ? (
            <span role="status" className="flex items-center gap-1.5 text-xs text-text-muted">
              <Spinner size="xs" decorative />
              Reconnecting…
            </span>
          ) : null}
          <Button
            variant="ghost"
            size="icon"
            aria-pressed={inspectOpen}
            aria-keyshortcuts="Meta+I Control+I"
            aria-label={inspectOpen ? 'Hide inspector' : 'Show inspector'}
            title={inspectOpen ? 'Hide inspector' : 'Show inspector'}
            onClick={toggleInspector}
          >
            <FiSidebar aria-hidden />
          </Button>
        </div>
      </header>
      {session.loadError === null ? null : (
        <p role="alert" className="m-0 border-b border-line px-6 py-2 text-sm text-danger">
          {session.loadError}
        </p>
      )}
      {session.loading && !hasContent ? (
        <div className="grid flex-1 place-items-center">
          <Spinner size="md" label="Loading the conversation" showLabel />
        </div>
      ) : null}
      {empty ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
          <Logo size={40} className="mb-1 rounded-lg" />
          <p className="m-0 text-xl font-semibold text-text">What should we work on?</p>
          <p className="m-0 max-w-md text-sm text-text-muted">
            Ask {assistantName} anything. It brings in the right experts and shows you what they
            did.
          </p>
        </div>
      ) : null}
      {hasContent ? (
        <Conversation
          turns={turns}
          queued={queued}
          onCancelQueued={cancelQueued}
          assistantName={assistantName}
          threadId={threadId}
          focusTurnId={focusTurnId}
        />
      ) : null}
      <div className="mx-auto flex w-full max-w-(--layout-measure) shrink-0 flex-col gap-2 px-6 pb-4">
        {notice === null ? null : (
          <NoticeBanner
            notice={notice}
            assistantName={assistantName}
            onRetry={retry}
            onDismiss={() => {
              setLocalNotice(null);
              dismissNotice();
            }}
          />
        )}
        {running === undefined ? null : <TurnBar turn={running} onStop={stop} />}
        <Composer
          value={draft}
          onChange={setDraft}
          onSend={send}
          onStop={stop}
          running={running !== undefined}
          working={working}
          lockedReason={lockedReason}
          placeholder={`Message ${assistantName}`}
        />
      </div>
      {inspectOpen ? (
        <Inspector>
          <DelegationInspector
            turn={inspectedTurn}
            tree={tree.data}
            treeError={tree.error === null ? null : describeError(tree.error)}
            agents={agents.data?.agents ?? []}
            assistantName={assistantName}
            onClose={() => {
              onInspectChange(false);
            }}
          />
        </Inspector>
      ) : null}
    </div>
  );
}
