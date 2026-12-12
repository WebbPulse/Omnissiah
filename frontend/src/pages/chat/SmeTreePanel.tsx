/**
 * The side panel that shows who Omnissiah can consult: the SME tree, with the
 * state of each node. It is for orientation only; nothing here starts a chat.
 */

import { useState, type ReactElement } from 'react';

import type { SmeKind, SmeNode, SmeState } from '../../api/chat';
import { Badge, Spinner, type BadgeVariant } from '../../vendor/webbpulse-ui/src';
import { Icon } from './icons';

const KIND_LABELS: Readonly<Record<SmeKind, string>> = {
  root: 'Omnissiah',
  team: 'Team',
  initiative: 'Initiative',
  project: 'Project',
  area: 'Area',
};

const STATE_BADGES: Readonly<Record<SmeState, { label: string; variant: BadgeVariant } | null>> = {
  active: null,
  paused: { label: 'Paused', variant: 'warning' },
  killed: { label: 'Stopped', variant: 'destructive' },
};

/** Props for {@link SmeTreePanel}. */
export interface SmeTreePanelProps {
  /** The tree, or null before the first read. */
  tree: SmeNode | null;
  /** Why the tree could not be read, or null. */
  error: string | null;
  /** The name the top of the tree is shown under. */
  assistantName: string;
  /** Closes the panel. */
  onClose: () => void;
}

/** Props for {@link TreeNode}. */
interface TreeNodeProps {
  node: SmeNode;
  depth: number;
  assistantName: string;
}

/**
 * One node and, once expanded, its children.
 *
 * @param props - The node, its depth and the assistant's name.
 * @returns The tree item.
 */
function TreeNode({ node, depth, assistantName }: TreeNodeProps): ReactElement {
  const [open, setOpen] = useState(depth < 1);
  const hasChildren = node.children.length > 0;
  const badge = STATE_BADGES[node.state];
  const name = node.kind === 'root' ? assistantName : node.name;
  return (
    <li
      role="treeitem"
      aria-expanded={hasChildren ? open : undefined}
      aria-label={name}
      className="chat-tree-item"
      data-state={node.state}
    >
      <div className="chat-tree-row" style={{ paddingInlineStart: `${depth * 14}px` }}>
        {hasChildren ? (
          <button
            type="button"
            className="chat-tree-toggle"
            aria-expanded={open}
            aria-label={open ? `Collapse ${name}` : `Expand ${name}`}
            onClick={() => {
              setOpen((value) => !value);
            }}
          >
            <Icon name="chevron" size={12} className="chat-chevron" />
          </button>
        ) : (
          <span className="chat-tree-spacer" aria-hidden="true" />
        )}
        <span className="chat-tree-name">{name}</span>
        {node.kind === 'root' ? null : (
          <span className="chat-tree-kind">{KIND_LABELS[node.kind]}</span>
        )}
        {badge === null ? null : (
          <Badge variant={badge.variant} title={node.state_reason ?? undefined}>
            {badge.label}
          </Badge>
        )}
      </div>
      {hasChildren && open ? (
        <ul role="group" className="chat-tree-group">
          {node.children.map((child) => (
            <TreeNode
              key={child.id}
              node={child}
              depth={depth + 1}
              assistantName={assistantName}
            />
          ))}
        </ul>
      ) : null}
    </li>
  );
}

/**
 * Renders the tree panel.
 *
 * @param props - The tree, its error and the close callback.
 * @returns The panel.
 */
export function SmeTreePanel({
  tree,
  error,
  assistantName,
  onClose,
}: SmeTreePanelProps): ReactElement {
  return (
    <aside className="chat-tree" aria-label={`Who ${assistantName} can consult`}>
      <div className="chat-tree-head">
        <span className="chat-sidebar-title">Experts</span>
        <button
          type="button"
          className="chat-icon-button"
          aria-label="Hide experts"
          onClick={onClose}
        >
          <Icon name="tree" size={14} />
        </button>
      </div>
      <p className="chat-tree-note">
        {assistantName} consults these experts for you. Ask in the chat and it routes the work.
      </p>
      {error === null ? null : (
        <p className="chat-sidebar-error" role="alert">
          {error}
        </p>
      )}
      {tree === null && error === null ? <Spinner size="sm" label="Loading experts" /> : null}
      {tree === null ? null : (
        <ul role="tree" aria-label="Experts" className="chat-tree-list">
          <TreeNode node={tree} depth={0} assistantName={assistantName} />
        </ul>
      )}
    </aside>
  );
}
