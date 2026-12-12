/**
 * The DOM ids the chat scrolls to when a link names part of a conversation.
 */

/**
 * The DOM id of a turn's article, for deep links.
 *
 * @param turnId - The turn.
 * @returns The id.
 */
export function turnElementId(turnId: string): string {
  return `turn-${turnId}`;
}
