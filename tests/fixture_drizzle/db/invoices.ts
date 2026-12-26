import * as p from 'drizzle-orm/pg-core';
import { id, money } from './helpers';
import { users } from './users';

export const billing = p.pgSchema('billing');

export const invoices = billing.table('invoices', {
  id: id(),
  userId: p.integer('user_id').notNull().references(() => users.id, { onDelete: 'cascade' }),
  total: money('total', { precision: 10, scale: 2 }),
  meta: p.jsonb('meta').default({ paid: false }),
});

export const members = p.pgTable(
  'members',
  (t) => ({ userId: t.integer('user_id'), invoiceId: t.uuid('invoice_id'), note: t.text() }),
  (t) => [p.primaryKey({ columns: [t.userId, t.invoiceId] })],
);

export const memberNotes = p.pgTable('member_notes', {
  id: p.integer().primaryKey(),
  userId: p.integer('user_id'),
  invoiceId: p.uuid('invoice_id'),
  profileOf: p.integer('profile_of').unique().references(() => users.id),
}, (t) => [
  p.foreignKey({ columns: [t.userId, t.invoiceId], foreignColumns: [members.userId, members.invoiceId] }),
]);
