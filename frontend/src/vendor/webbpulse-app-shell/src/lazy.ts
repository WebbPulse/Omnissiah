/**
 * Lazy components that recover from a stale chunk and can be loaded ahead of
 * use.
 *
 * @packageDocumentation
 */

import {
  createElement,
  lazy,
  type ComponentType,
  type FunctionComponent,
  type LazyExoticComponent,
  type ReactElement,
} from 'react';

import {
  isChunkLoadError,
  joinChunkReload,
  type ChunkReloadOptions,
} from './chunk';

/** A module whose default export is the component to render. */
export interface DefaultExport<P extends object> {
  default: ComponentType<P>;
}

/** A component split into its own chunk that can be loaded ahead of use. */
export type RecoverableLazy<P extends object> = FunctionComponent<P> & {
  /**
   * Loads the chunk without rendering it. Resolves once the component will
   * render without suspending; rejects, without reloading, when the chunk
   * fails, and the next call tries again.
   */
  preload: () => Promise<void>;
};

/**
 * Wraps a dynamic import in a component that suspends like `React.lazy`, and
 * recovers when the chunk is gone because a deploy replaced it.
 *
 * A chunk error while rendering joins or starts one page reload through
 * {@link joinChunkReload} and keeps suspending while the page goes. Any other
 * failure, or a chunk error inside the reload window, is thrown to the nearest
 * error boundary, and the next render makes a fresh attempt rather than
 * replaying the cached rejection.
 *
 * Once `preload` has resolved the component renders synchronously, so a
 * prerendered route hydrates without suspending.
 *
 * @param load - The dynamic import, such as `() => import('./Page')`.
 * @param options - How a chunk reload is remembered and started.
 * @returns The component, with `preload` attached.
 */
export function lazyWithRecovery<P extends object>(
  load: () => Promise<DefaultExport<P>>,
  options: ChunkReloadOptions = {}
): RecoverableLazy<P> {
  let loaded: ComponentType<P> | undefined;
  let pending: Promise<ComponentType<P>> | undefined;

  /**
   * Loads the chunk once, forgetting a failed attempt so the next call retries.
   *
   * @returns The loaded component.
   */
  const fetchComponent = (): Promise<ComponentType<P>> => {
    pending ??= load().then(
      (module) => {
        loaded = module.default;
        return module.default;
      },
      (error: unknown) => {
        pending = undefined;
        throw error;
      }
    );
    return pending;
  };

  /**
   * Builds a fresh `React.lazy` that reloads for a chunk error and replaces itself after any other failure.
   *
   * @returns The lazy component.
   */
  const makeDeferred = (): LazyExoticComponent<ComponentType<P>> =>
    lazy(async () => {
      try {
        return { default: await fetchComponent() };
      } catch (error) {
        if (isChunkLoadError(error) && joinChunkReload(options)) {
          return new Promise<never>(() => undefined);
        }
        deferred = makeDeferred();
        throw error;
      }
    });

  let deferred = makeDeferred();

  /**
   * Renders the loaded component, or suspends on the chunk until it arrives.
   *
   * @param props - Passed through to the loaded component.
   * @returns The element to render.
   */
  const Recoverable = (props: P): ReactElement => {
    if (loaded !== undefined) return createElement(loaded, props);
    return createElement(deferred, props);
  };

  /**
   * Loads the chunk without rendering it.
   *
   * @returns Resolves once the component is loaded.
   */
  const preload = async (): Promise<void> => {
    await fetchComponent();
  };

  return Object.assign(Recoverable, { preload });
}
