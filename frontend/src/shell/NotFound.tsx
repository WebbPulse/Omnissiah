/**
 * The page shown for an address that matches no route.
 */

import type { ReactElement } from 'react';
import { FiCompass } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import { paths } from '../app/paths';
import { EmptyState } from '../vendor/webbpulse-ui/src';

/**
 * Tells the person the page does not exist and links back to chat.
 *
 * @returns The page.
 */
export function NotFound(): ReactElement {
  return (
    <div className="flex h-full items-center justify-center p-8">
      <EmptyState
        icon={<FiCompass />}
        title="Page not found"
        message="Nothing lives at this address."
        action={
          <Link to={paths.chat()} className="text-sm text-accent hover:underline">
            Go to chat
          </Link>
        }
      />
    </div>
  );
}
