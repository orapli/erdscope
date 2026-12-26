import { customType, pgTableCreator, timestamp, uuid } from 'drizzle-orm/pg-core';

export const createTable = pgTableCreator((name) => `app_${name}`);

export const id = () => uuid('id').primaryKey().defaultRandom();

export const stamps = {
  createdAt: timestamp('created_at', { withTimezone: true }).defaultNow().notNull(),
  updatedAt: timestamp('updated_at'),
};

export const money = customType<{ data: number; config: { precision?: number; scale?: number } }>({
  dataType: (config) => {
    if (config?.precision && config?.scale) {
      return `numeric(${config.precision}, ${config.scale})`;
    }
    return 'numeric';
  },
});
