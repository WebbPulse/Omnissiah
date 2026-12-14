/**
 * One tool call as a one-line row: the tool and its input, the policy's
 * decision, and the arguments and result once opened.
 */

import { useState, type ReactElement } from 'react';
import { FiAlertTriangle, FiChevronRight, FiShield, FiTool } from 'react-icons/fi';

import { cn, Spinner } from '../../vendor/webbpulse-ui/src';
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
    <div
      data-state={state}
      className={cn(
        'my-1 rounded-md border text-sm',
        denied ? 'border-danger/40 bg-danger/5' : 'border-transparent',
      )}
    >
      <button
        type="button"
        aria-expanded={open}
        disabled={!hasDetail}
        onClick={() => {
          setOpen((value) => !value);
        }}
        className="flex h-7 w-full min-w-0 items-center gap-2 rounded-md px-2 text-left hover:bg-hover disabled:cursor-default disabled:hover:bg-transparent"
      >
        <FiChevronRight
          aria-hidden
          className={cn(
            'size-3 shrink-0 text-text-faint transition-transform',
            open && 'rotate-90',
            !hasDetail && 'invisible',
          )}
        />
        <span className="flex size-4 shrink-0 items-center justify-center">
          {running ? (
            <Spinner size="xs" label={`Running ${call.name}`} />
          ) : denied ? (
            <FiShield aria-hidden className="size-3.5 text-danger" />
          ) : call.is_error ? (
            <FiAlertTriangle aria-hidden className="size-3.5 text-warning" />
          ) : (
            <FiTool aria-hidden className="size-3.5 text-text-faint" />
          )}
        </span>
        <span
          className={cn(
            'shrink-0 font-mono text-xs font-medium',
            denied ? 'text-danger line-through' : 'text-text',
          )}
        >
          {call.name}
        </span>
        {call.input_summary === '' ? null : (
          <span
            className="min-w-0 flex-1 truncate font-mono text-xs text-text-muted"
            title={call.input_summary}
          >
            {call.input_summary}
          </span>
        )}
        <span
          className={cn(
            'ml-auto shrink-0 text-2xs font-medium',
            denied ? 'text-danger' : call.is_error ? 'text-warning' : 'text-text-faint',
          )}
        >
          {denied ? 'Denied by policy' : call.is_error ? 'Failed' : running ? 'Running' : null}
        </span>
      </button>
      {denied ? (
        <p role="note" className="m-0 pr-2 pb-1.5 pl-9 text-xs text-danger">
          {call.reason ?? 'The policy denied this call.'}
        </p>
      ) : null}
      {open ? (
        <div className="flex flex-col gap-2 px-2 pt-1 pb-2 pl-9">
          {call.input_summary === '' ? null : (
            <div>
              <span className="text-2xs font-medium text-text-faint uppercase">Input</span>
              <pre className="m-0 mt-0.5 max-h-60 overflow-auto rounded-sm bg-raised p-2 font-mono text-xs whitespace-pre-wrap text-text">
                {call.input_summary}
              </pre>
            </div>
          )}
          {call.result_summary === null ? null : (
            <div>
              <span className="text-2xs font-medium text-text-faint uppercase">
                {call.is_error ? 'Error' : 'Result'}
              </span>
              <pre className="m-0 mt-0.5 max-h-60 overflow-auto rounded-sm bg-raised p-2 font-mono text-xs whitespace-pre-wrap text-text">
                {call.result_summary}
              </pre>
            </div>
          )}
        </div>
      ) : null}
    </div>
  );
}
