/**
 * One exchange in the conversation: the person's message, then Omnissiah's
 * reply with its tool calls, delegations, outcome and cost.
 */

import type { ReactElement } from 'react';

import { Spinner } from '../../vendor/webbpulse-ui/src';
import { BlockList } from './Blocks';
import { usageParts } from './format';
import { Icon } from './icons';
import type { TurnView } from './transcript';

/** Props for {@link TurnItem}. */
export interface TurnItemProps {
  /** The turn. */
  turn: TurnView;
  /** The name the assistant speaks under. */
  assistantName: string;
}

/**
 * Renders one turn.
 *
 * @param props - The turn and the assistant's name.
 * @returns The turn.
 */
export function TurnItem({ turn, assistantName }: TurnItemProps): ReactElement {
  const busy = turn.status === 'running' || turn.status === 'sending';
  const footer = usageParts(turn.usage, turn.cost_usd, turn.elapsed_ms);
  const failureTitle = turn.problem?.title ?? 'The turn failed.';
  const failureDetail = turn.problem?.detail ?? null;

  return (
    <article className="chat-turn" data-status={turn.status} aria-busy={busy}>
      {turn.user === null ? null : (
        <div className="chat-user">
          <p className="chat-user-text">{turn.user.text}</p>
        </div>
      )}
      <div className="chat-reply">
        <div className="chat-reply-head">
          <span className="chat-avatar" aria-hidden="true">
            {assistantName.charAt(0)}
          </span>
          <span className="chat-reply-name">{assistantName}</span>
        </div>
        <div className="chat-reply-body">
          <BlockList blocks={turn.blocks} />
          {busy && turn.blocks.length === 0 ? (
            <Spinner size="sm" label="Thinking" showLabel className="chat-thinking" />
          ) : null}
          {turn.status === 'failed' ? (
            <div className="chat-failure" role="alert">
              <Icon name="alert" size={16} />
              <div>
                <p className="chat-failure-title">{failureTitle}</p>
                {failureDetail === null ? null : (
                  <p className="chat-failure-detail">{failureDetail}</p>
                )}
              </div>
            </div>
          ) : null}
          {turn.status === 'stopped' ? <p className="chat-stopped">Stopped</p> : null}
          {footer.length === 0 || busy ? null : (
            <p className="chat-usage" aria-label="Turn usage">
              {footer.join(' · ')}
            </p>
          )}
        </div>
      </div>
    </article>
  );
}
