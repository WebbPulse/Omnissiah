import { act, cleanup, render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import {
  createMemoryRouter,
  data,
  Link,
  MemoryRouter,
  Outlet,
  Route,
  RouterProvider,
  Routes,
} from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  RouteErrorBoundary,
  RouteErrorElement,
  summarizeRouteError,
  type RouteErrorElementProps,
  type RouteErrorFallbackProps,
} from './react-router';

const SECRET = 'connection refused at db-internal:5432';

const chunkError = (): TypeError =>
  new TypeError(
    'Failed to fetch dynamically imported module: /assets/Page-abc.js'
  );

/**
 * Throws the given error while `throwing.current` is true.
 *
 * @param props - The error and the switch.
 * @returns The page text once the switch is off.
 */
function Thrower(props: {
  error: unknown;
  throwing: { current: boolean };
}): string {
  if (props.throwing.current) throw props.error;
  return 'page';
}

/**
 * Throws a value the way a loader throws a response.
 *
 * @param value - The value to throw.
 * @returns Never; it always throws.
 */
function rejectWith(value: unknown): never {
  throw value;
}

/**
 * Renders a data router whose only route throws from its element or loader,
 * with a {@link RouteErrorElement} as its error element.
 *
 * @param route - What the route throws, and from where.
 * @param props - Props for the error element.
 */
function renderErrorElement(
  route: { element: ReactNode } | { loader: () => never },
  props: RouteErrorElementProps = {}
): void {
  const router = createMemoryRouter([
    {
      path: '/',
      ...route,
      errorElement: <RouteErrorElement {...props} />,
    },
  ]);
  render(<RouterProvider router={router} />);
}

/**
 * Draws what a fallback was handed, so tests can read it.
 *
 * @param props - The fallback props.
 * @returns The fallback markup.
 */
function Probe(props: RouteErrorFallbackProps): ReactNode {
  return (
    <p>
      kind={props.kind} status={String(props.status)} reloading=
      {String(props.reloading)}
    </p>
  );
}

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
  vi.spyOn(console, 'warn').mockImplementation(() => undefined);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('summarizeRouteError', () => {
  it('drops the message and keeps only the kind', () => {
    expect(summarizeRouteError(new Error(SECRET))).toEqual({
      kind: 'error',
      status: undefined,
    });
    expect(summarizeRouteError(chunkError())).toEqual({
      kind: 'chunk',
      status: undefined,
    });
  });
});

describe('RouteErrorElement', () => {
  it('shows the generic copy for a route that throws, never its message', async () => {
    const onError = vi.fn<(error: unknown) => void>();
    const error = new Error(SECRET);
    renderErrorElement(
      { element: <Thrower error={error} throwing={{ current: true }} /> },
      { onError }
    );
    expect(
      (await screen.findByRole('alert')).querySelector('h1')?.textContent
    ).toBe('Something went wrong');
    expect(document.body.textContent).not.toContain(SECRET);
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledWith(error);
  });

  it('shows the not-found copy for a 404 response', async () => {
    renderErrorElement({
      loader: () => rejectWith(data(SECRET, { status: 404 })),
    });
    expect(await screen.findByText('Page not found')).toBeTruthy();
    expect(document.body.textContent).not.toContain(SECRET);
  });

  it('takes its copy from props and hands other statuses to the fallback', async () => {
    renderErrorElement(
      {
        loader: () => rejectWith(data(null, { status: 503 })),
      },
      {
        copy: {
          response: { title: 'Down', body: 'Back soon.', action: 'Retry' },
        },
      }
    );
    expect(await screen.findByText('Down')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
    cleanup();

    renderErrorElement(
      {
        loader: () => rejectWith(data(null, { status: 503 })),
      },
      { fallback: (props) => <Probe {...props} /> }
    );
    expect(
      await screen.findByText('kind=response status=503 reloading=false')
    ).toBeTruthy();
  });

  it('starts chunk recovery once and shows the reloading copy', async () => {
    const recoverChunk = vi.fn(() => true);
    renderErrorElement(
      {
        element: <Thrower error={chunkError()} throwing={{ current: true }} />,
      },
      { recoverChunk, copy: { reloading: 'Updating.' } }
    );
    expect(await screen.findByText('Updating.')).toBeTruthy();
    expect(screen.getByRole('status')).toBeTruthy();
    expect(recoverChunk).toHaveBeenCalledTimes(1);
  });

  it('offers a reload when the chunk reload window is spent', async () => {
    const recoverChunk = vi.fn(() => false);
    renderErrorElement(
      {
        element: <Thrower error={chunkError()} throwing={{ current: true }} />,
      },
      { recoverChunk }
    );
    expect(await screen.findByText('A new version is available')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Reload' })).toBeTruthy();
  });
});

describe('RouteErrorBoundary', () => {
  /**
   * Renders two routes inside the boundary, the first throwing while the
   * switch is on.
   *
   * @param error - What the first route throws.
   * @param throwing - The switch.
   * @param recoverChunk - Started for a chunk error.
   */
  function renderBoundary(
    error: unknown,
    throwing: { current: boolean },
    recoverChunk?: () => boolean
  ): void {
    render(
      <MemoryRouter initialEntries={['/broken']}>
        <Link to="/other">other</Link>
        <Routes>
          <Route
            element={
              <RouteErrorBoundary
                fallback={(props) => <Probe {...props} />}
                {...(recoverChunk === undefined ? {} : { recoverChunk })}
              >
                <Outlet />
              </RouteErrorBoundary>
            }
          >
            <Route
              path="/broken"
              element={<Thrower error={error} throwing={throwing} />}
            />
            <Route path="/other" element={<p>other page</p>} />
          </Route>
        </Routes>
      </MemoryRouter>
    );
  }

  it('draws the fallback for a route error and recovers on navigation', () => {
    renderBoundary(new Error(SECRET), { current: true });
    expect(
      screen.getByText('kind=error status=undefined reloading=false')
    ).toBeTruthy();
    act(() => {
      screen.getByText('other').click();
    });
    expect(screen.getByText('other page')).toBeTruthy();
  });

  it('hands a chunk error to recovery and reports the reload', () => {
    const recoverChunk = vi.fn(() => true);
    renderBoundary(chunkError(), { current: true }, recoverChunk);
    expect(
      screen.getByText('kind=chunk status=undefined reloading=true')
    ).toBeTruthy();
    expect(recoverChunk).toHaveBeenCalledTimes(1);
  });

  it('draws the default copy without the error text', () => {
    render(
      <MemoryRouter>
        <RouteErrorBoundary
          copy={{ error: { title: 'Broke', body: 'Sorry.', action: 'Again' } }}
        >
          <Thrower error={new Error(SECRET)} throwing={{ current: true }} />
        </RouteErrorBoundary>
      </MemoryRouter>
    );
    expect(screen.getByText('Broke')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Again' })).toBeTruthy();
    expect(document.body.textContent).not.toContain(SECRET);
  });
});
