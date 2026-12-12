/**
 * The constraints page: the hub's cross-area constraints, such as a freeze on
 * a branch, that every merge is judged against, with controls for the owner
 * and designated writers to add and lift them.
 */

import { useCallback, useState, type ReactElement } from 'react';
import { FiLock } from 'react-icons/fi';
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom';

import type { ConstraintsView } from '../../api/constraints';
import { paths, type ConstraintsState as ConstraintsTab } from '../../app/paths';
import { useBreadcrumbs, type Crumb } from '../../shell/shellSlots';
import { useShortcut } from '../../shell/shortcuts/context';
import { PageHeader, Panel } from '../../ui';
import { Button, EmptyState, Tabs } from '../../vendor/webbpulse-ui/src';
import { QueryBoundary } from '../scopes/QueryBoundary';
import { LiftConstraintDialog, NewConstraintDialog } from './ConstraintDialogs';
import { ConstraintsTable } from './ConstraintsTable';
import { CONSTRAINT_TABS, onTab, tabOf } from './rules';
import { useConstraintCommands } from './useConstraintCommands';
import { useConstraints } from './useConstraints';

const INTRO =
  'The workspace hub records constraints, such as a freeze on a branch, and the merge gate refuses any merge an active one forbids. The CLI manages the same records with omnissiah constraints.';

const EMPTY_MESSAGES: Record<ConstraintsTab, string> = {
  active: 'No constraints are active. The merge gate allows every merge.',
  lifted: 'Nothing has been lifted or has expired yet.',
  all: 'No constraints have been recorded.',
};

const NEW_CRUMBS: readonly Crumb[] = [{ label: 'New constraint' }];
const NO_CRUMBS: readonly Crumb[] = [];

/**
 * Says why the person asking may not change constraints.
 *
 * @param principal - The person the server acts as.
 * @returns One line for the page.
 */
function readOnlyNote(principal: string): string {
  return `You are ${principal}. Only the ownership config's owner or a designated writer may add or lift constraints.`;
}

/**
 * Picks the one action an empty tab offers: the full list from a filtered tab,
 * or a new constraint from the full list when the person may write.
 *
 * @param tab - The empty tab.
 * @param mayWrite - Whether the person asking may add constraints.
 * @param chooseTab - Switches tabs.
 * @param create - Opens the new constraint dialog.
 * @returns The action, or undefined when there is none to offer.
 */
function emptyAction(
  tab: ConstraintsTab,
  mayWrite: boolean,
  chooseTab: (tab: ConstraintsTab) => void,
  create: () => void,
): ReactElement | undefined {
  if (tab !== 'all') {
    return (
      <Button
        variant="outline"
        size="sm"
        onClick={() => {
          chooseTab('all');
        }}
      >
        Show all constraints
      </Button>
    );
  }
  return mayWrite ? (
    <Button variant="outline" size="sm" onClick={create}>
      New constraint
    </Button>
  ) : undefined;
}

/** Props for {@link ConstraintsList}. */
interface ConstraintsListProps {
  /** The loaded constraints. */
  view: ConstraintsView;
  /** The tab on show. */
  tab: ConstraintsTab;
  /** Whether a write is in flight. */
  busy: boolean;
  /** Switches tabs. */
  onChooseTab: (tab: ConstraintsTab) => void;
  /** Opens the new constraint dialog. */
  onCreate: () => void;
  /** Asks to lift a constraint. */
  onLift: (constraintId: string) => void;
}

/**
 * Renders the tabs and the table for the loaded constraints.
 *
 * @param props - The constraints, the tab and the handlers.
 * @returns The list.
 */
function ConstraintsList({
  view,
  tab,
  busy,
  onChooseTab,
  onCreate,
  onLift,
}: ConstraintsListProps): ReactElement {
  const tabs = CONSTRAINT_TABS.map((item) => ({
    ...item,
    count: view.constraints.filter((constraint) => onTab(constraint, item.value)).length,
  }));
  const shown = view.constraints.filter((constraint) => onTab(constraint, tab));
  return (
    <>
      {view.may_write ? null : (
        <p className="text-sm text-text-muted">{readOnlyNote(view.principal)}</p>
      )}
      <Panel title="Recorded constraints">
        <div className="px-4 pt-2">
          <Tabs
            listOnly
            label="Constraint state"
            tabs={tabs}
            value={tab}
            onValueChange={onChooseTab}
          />
        </div>
        <ConstraintsTable
          constraints={shown}
          mayWrite={view.may_write}
          busy={busy}
          onLift={onLift}
          emptyState={
            <EmptyState
              icon={<FiLock aria-hidden className="size-5" />}
              title="No constraints"
              message={EMPTY_MESSAGES[tab]}
              action={emptyAction(tab, view.may_write, onChooseTab, onCreate)}
            />
          }
        />
      </Panel>
    </>
  );
}

/**
 * Renders the constraints page. `?state=` picks the tab and
 * `/constraints/new` opens the new constraint dialog.
 *
 * @returns The page.
 */
export default function ConstraintsPage(): ReactElement {
  const state = useConstraints();
  const navigate = useNavigate();
  const location = useLocation();
  const [params] = useSearchParams();
  const tab = tabOf(params.get('state'));
  const [lifting, setLifting] = useState<string | null>(null);
  const view = state.query.data;
  const mayWrite = view?.may_write ?? false;
  const creating = location.pathname === paths.newConstraint();
  useBreadcrumbs(creating ? NEW_CRUMBS : NO_CRUMBS);

  const create = useCallback(() => {
    void navigate(paths.newConstraint());
  }, [navigate]);

  const closeNew = useCallback(() => {
    void navigate(paths.constraints(), { replace: true });
  }, [navigate]);

  const chooseTab = useCallback(
    (next: ConstraintsTab) => {
      void navigate(paths.constraints(next));
    },
    [navigate],
  );

  useConstraintCommands(view, create, setLifting);
  useShortcut('n', create, { label: 'New constraint', scope: 'Constraints', enabled: mayWrite });

  const actions = mayWrite ? (
    <Button asChild>
      <Link to={paths.newConstraint()}>New constraint</Link>
    </Button>
  ) : null;

  return (
    <div className="mx-auto flex max-w-(--measure) flex-col gap-6 p-6">
      <PageHeader title="Constraints" description={INTRO} actions={actions} />
      <QueryBoundary query={state.query} noun="constraints">
        {(loaded) => (
          <ConstraintsList
            view={loaded}
            tab={tab}
            busy={state.busy}
            onChooseTab={chooseTab}
            onCreate={create}
            onLift={setLifting}
          />
        )}
      </QueryBoundary>
      <NewConstraintDialog open={creating && mayWrite} state={state} onClose={closeNew} />
      <LiftConstraintDialog
        target={lifting}
        state={state}
        onClose={() => {
          setLifting(null);
        }}
      />
    </div>
  );
}
