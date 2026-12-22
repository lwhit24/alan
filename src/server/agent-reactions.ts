import type { Pool } from 'pg';
import { isMessageReaction, reactionEmoji } from '../shared/emoji.ts';
import type { AgentReactionResult, MessageReaction } from '../shared/contracts.ts';
import { transaction } from './transaction.ts';
import { lockThread } from './thread.ts';

export interface AgentReactionInput {
  threadId: string;
  turnId: string;
  messageId: string;
  reaction: MessageReaction | null;
  signal?: AbortSignal;
}

export function createAgentReactionService(dependencies: {
  pool: Pool;
  ownerId: string;
  refresh(): void;
  deliver?(
    messageId: string,
    reaction: string | null,
    signal?: AbortSignal,
  ): Promise<'sent' | 'unsupported' | 'absent'>;
}) {
  async function react(input: AgentReactionInput): Promise<AgentReactionResult> {
    input.signal?.throwIfAborted();
    if (input.reaction !== null && !isMessageReaction(input.reaction))
      throw new Error('Choose one emoji reaction.');
    let removed: string | null = null;
    let previous: string | null = null;
    let remote = false;
    let result = await transaction(async (client): Promise<AgentReactionResult> => {
      let result: AgentReactionResult;
      const thread = await lockThread(client, dependencies.ownerId);
      input.signal?.throwIfAborted();
      const current =
        thread.id === input.threadId
          ? await client.query(
              `SELECT u.channel,u.source FROM turns u
               WHERE u.id=$1 AND u.owner_id=$2 AND u.thread_id=$3 AND u.status='running' FOR NO KEY UPDATE`,
              [input.turnId, dependencies.ownerId, thread.id],
            )
          : { rowCount: 0, rows: [] };
      if (!current.rowCount) throw new Error('This turn is no longer active.');
      input.signal?.throwIfAborted();
      const turn = current.rows[0];
      remote = Boolean(turn.channel && turn.channel !== 'web');
      if (turn.source !== 'user') {
        result = { status: 'skipped', reason: 'unavailable' };
      } else {
        const target = await client.query(
          `SELECT m.assistant_reaction,m.assistant_reacted_at,m.assistant_reaction_status FROM messages m
           WHERE m.id=$1 AND m.owner_id=$2 AND m.role='user' AND m.thread_id=$3
           FOR UPDATE OF m`,
          [input.messageId, dependencies.ownerId, thread.id],
        );
        if (!target.rowCount) throw new Error('The message cannot receive this reaction.');
        const message = target.rows[0];
        previous = message.assistant_reaction;
        if (['sending', 'uncertain'].includes(message.assistant_reaction_status))
          return { status: 'skipped', reason: 'delivery_failed' };
        const unchanged =
          input.reaction === null
            ? message.assistant_reaction === null
            : message.assistant_reaction !== null &&
              reactionEmoji(message.assistant_reaction) === reactionEmoji(input.reaction);
        if (unchanged) result = { status: 'unchanged' };
        else if (input.reaction === null) {
          await client.query(
            `UPDATE messages SET assistant_reaction=NULL,assistant_reaction_status='sending' WHERE id=$1`,
            [input.messageId],
          );
          removed = message.assistant_reaction;
          result = { status: 'updated' };
        } else {
          await client.query(
            `UPDATE messages SET assistant_reaction=$2,assistant_reacted_at=clock_timestamp(),assistant_reaction_status='sending' WHERE id=$1`,
            [input.messageId, reactionEmoji(input.reaction)],
          );
          result = { status: 'updated' };
        }
      }
      input.signal?.throwIfAborted();
      return result;
    }, dependencies.pool);
    if (result.status === 'updated' && (dependencies.deliver || remote)) {
      const shown = input.reaction === null ? null : reactionEmoji(input.reaction);
      const delivered = dependencies.deliver
        ? await dependencies
            .deliver(input.messageId, shown, input.signal)
            .catch(() => 'failed' as const)
        : 'absent';
      const unavailable = delivered === 'unsupported' || (delivered === 'absent' && remote);
      if (delivered === 'failed') {
        await dependencies.pool.query(
          "UPDATE messages SET assistant_reaction_status='uncertain',assistant_reaction=COALESCE(assistant_reaction,$3) WHERE id=$1 AND owner_id=$2",
          [input.messageId, dependencies.ownerId, previous],
        );
        result = { status: 'skipped', reason: 'delivery_failed' };
      } else if (unavailable && shown !== null) {
        await dependencies.pool.query(
          `UPDATE messages SET assistant_reaction=$4,assistant_reacted_at=NULL,assistant_reaction_status='sent' WHERE id=$1 AND owner_id=$3 AND assistant_reaction=$2`,
          [input.messageId, shown, dependencies.ownerId, previous],
        );
        result = {
          status: 'skipped',
          reason: delivered === 'absent' ? 'unavailable' : 'unsupported',
        };
      } else if (unavailable && removed) {
        await dependencies.pool.query(
          `UPDATE messages SET assistant_reaction=$2,assistant_reaction_status='sent' WHERE id=$1 AND owner_id=$3 AND assistant_reaction IS NULL`,
          [input.messageId, removed, dependencies.ownerId],
        );
        result = {
          status: 'skipped',
          reason: delivered === 'absent' ? 'unavailable' : 'unsupported',
        };
      }
    }
    if (result.status === 'updated')
      await dependencies.pool.query(
        "UPDATE messages SET assistant_reaction_status='sent' WHERE id=$1 AND owner_id=$2",
        [input.messageId, dependencies.ownerId],
      );
    if (
      result.status === 'updated' ||
      (result.status === 'skipped' && result.reason === 'delivery_failed')
    )
      dependencies.refresh();
    return result;
  }
  return { react };
}
