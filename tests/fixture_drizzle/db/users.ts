import { relations, sql } from 'drizzle-orm';
import {
  type AnyPgColumn, index, integer, pgEnum, serial, text, uniqueIndex, varchar,
} from 'drizzle-orm/pg-core';
import { ROLES } from '../roles';
import { createTable, stamps } from './helpers';
import { invoices } from './invoices';

export const roleEnum = pgEnum('role', ROLES);

/* users: text('not_a_column') */
export const users = createTable(
  'users',
  {
    id: serial('id').primaryKey(),
    email: varchar('email', { length: 255 }).notNull().unique(), // it's unique
    role: roleEnum('role').default('user').notNull(),
    plan: text('plan', { enum: ['free', 'pro'] }).$type<'free' | 'pro'>(),
    managerId: integer('manager_id').references((): AnyPgColumn => users.id),
    tags: text('tags').array().default([]),
    ...stamps,
  },
  (t) => ({
    byRole: index('by_role').on(t.role, t.email.desc()),
    lower: uniqueIndex('lower_email').on(sql`lower(${t.email})`),
    oneBoss: uniqueIndex('one_boss').on(t.managerId).where(sql`${t.role} = 'admin'`),
  }),
);

export const usersRelations = relations(users, ({ one, many }) => ({
  invoices: many(invoices),
  boss: one(users, { fields: [users.managerId], references: [users.id] }),
}));
