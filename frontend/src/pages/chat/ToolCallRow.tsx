/**
 * One tool call as a collapsible row: the tool and its input, the policy's
 * decision, and the result once it returns.
 */

import { useState, type ReactElement } from 'react';

import { Spinner } from '../../vendor/webbpulse-ui/src';
import { Icon } from './icons';
import type { ToolCallView } from './transcript';

/** Props for {@link ToolCallRow}. */
export interface ToolCallRowProps {
  /** The call. */
  call: ToolCallView;
}

/**
 * Renders a tool call. A denied call shows the policy's reason without
 * expanding, since that is what the person needs to see.
 *
 * @param props - The call.
 * @returns The row.
 */
export function ToolCallRow({ call }: ToolCallRowProps): ReactElement {
  const [open, setOpen] = useState(false);
  const denied = call.decision === 'denied';
  const running = !call.finished && !denied;
  const state = denied ? 'denied' : call.is_error ? 'error' : running ? 'running' : 'done';
  const hasDetail = call.input_summary !== '' || call.result_summary !== null;

  return (
    <div className="chat-tool" data-state={state}>
      <button
        type="button"
        className="chat-tool-head"
        aria-expanded={open}
        disabled={!hasDetail}
        onClick={() => {
          setOpen((value) => !value);
        }}
      >
        <Icon name="chevron" size={12} className="chat-chevron" />
        <span className="chat-tool-icon">
          {running ? (
            <Spinner size="sm" label={`Running ${call.name}`} />
          ) : (
            <Icon name={denied ? 'shield' : call.is_error ? 'alert' : 'tool'} size={14} />
          )}
        </span>
        <span className="chat-tool-name">{call.name}</span>
        {call.input_summary === '' ? null : (
          <span className="chat-tool-input">{call.input_summary}</span>
        )}
        <span className="chat-tool-status">
          {denied ? 'Denied by policy' : call.is_error ? 'Failed' : running ? 'Running' : null}
        </span>
      </button>
      {denied ? (
        <p className="chat-tool-denial" role="note">
          <Icon name="shield" size={13} />
          <span>{call.reason ?? 'The policy denied this call.'}</span>
        </p>
      ) : null}
      {open ? (
        <div className="chat-tool-detail">
          {call.input_summary === '' ? null : (
            <div>
              <span className="chat-tool-label">Input</span>
              <pre>{call.input_summary}</pre>
            </div>
          )}
          {call.result_summary === null ? null : (
            <div>
              <span className="chat-tool-label">{call.is_error ? 'Error' : 'Result'}</span>
              <pre>{call.result_summary}</pre>
            </div>
          )}
        </div>
      ) : null}
    </div>
  );
}
