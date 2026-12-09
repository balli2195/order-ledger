"""Database pool and schema migrations."""
from __future__ import annotations

import os

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://localhost/orders")

pool: AsyncConnectionPool | None = None


async def open_pool() -> AsyncConnectionPool:
    global pool
    pool = AsyncConnectionPool(
        DATABASE_URL,
        min_size=1,
        max_size=int(os.environ.get("DB_POOL_MAX", "8")),
        # JIT compiling made the Leads list ~30x slower (0.8 s vs 30 ms) once it got the Transparency brand columns
        kwargs={"row_factory": dict_row, "autocommit": False, "options": "-c jit=off"},
        open=False,
    )
    await pool.open(wait=True, timeout=30)
    await migrate()
    return pool


async def close_pool() -> None:
    if pool is not None:
        await pool.close()


# Each entry runs once, in order. Never edit a shipped entry; append a new one.
MIGRATIONS: list[str] = [
    # 1: core tables
    """
    CREATE EXTENSION IF NOT EXISTS pgcrypto;

    CREATE TABLE users (
        id            serial PRIMARY KEY,
        email         text NOT NULL UNIQUE,
        name          text NOT NULL DEFAULT '',
        password_hash text,
        role          text NOT NULL CHECK (role IN ('owner','editor','viewer')),
        active        boolean NOT NULL DEFAULT true,
        session_ver   integer NOT NULL DEFAULT 1,
        created_at    timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE orders (
        id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        order_date  date NOT NULL,
        store       text NOT NULL,
        email       text,
        order_total numeric(12,2),
        order_ref   text,
        notes       text,
        created_at  timestamptz NOT NULL DEFAULT now(),
        updated_at  timestamptz NOT NULL DEFAULT now(),
        created_by  integer REFERENCES users(id) ON DELETE SET NULL,
        updated_by  integer REFERENCES users(id) ON DELETE SET NULL,
        legacy_id   uuid UNIQUE
    );
    CREATE INDEX orders_date_idx  ON orders (order_date DESC);
    CREATE INDEX orders_store_idx ON orders (lower(store));
    CREATE INDEX orders_ref_idx   ON orders (lower(order_ref));

    CREATE TABLE order_items (
        id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        order_id      uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        asin          text,
        product_title text,
        shade         text,
        set_type      text,
        qty_ordered   integer NOT NULL DEFAULT 1,
        cost_per_unit numeric(12,4),
        created_at    timestamptz NOT NULL DEFAULT now(),
        updated_at    timestamptz NOT NULL DEFAULT now(),
        legacy_id     uuid UNIQUE
    );
    CREATE INDEX order_items_order_idx ON order_items (order_id);
    CREATE INDEX order_items_asin_idx  ON order_items (upper(asin));

    CREATE TABLE set_types (
        name text PRIMARY KEY
    );

    CREATE TABLE settings (
        key   text PRIMARY KEY,
        value jsonb NOT NULL
    );
    INSERT INTO settings (key, value) VALUES ('daily_target', '6800');

    CREATE TABLE audit_log (
        id        bigserial PRIMARY KEY,
        at        timestamptz NOT NULL DEFAULT now(),
        user_id   integer REFERENCES users(id) ON DELETE SET NULL,
        source    text NOT NULL,
        action    text NOT NULL,
        entity    text NOT NULL,
        entity_id uuid,
        order_id  uuid,
        before    jsonb,
        after     jsonb
    );
    CREATE INDEX audit_log_order_idx ON audit_log (order_id, at DESC);
    CREATE INDEX audit_log_at_idx    ON audit_log (at DESC);

    CREATE TABLE oauth_clients (
        client_id  text PRIMARY KEY,
        info       jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE oauth_codes (
        code       text PRIMARY KEY,
        data       jsonb NOT NULL,
        expires_at timestamptz NOT NULL
    );
    CREATE TABLE oauth_tokens (
        token      text PRIMARY KEY,
        kind       text NOT NULL CHECK (kind IN ('access','refresh')),
        client_id  text NOT NULL,
        user_id    integer REFERENCES users(id) ON DELETE CASCADE,
        scopes     text[] NOT NULL DEFAULT '{}',
        resource   text,
        pair       text,
        expires_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE oauth_pending (
        id         text PRIMARY KEY,
        client_id  text NOT NULL,
        params     jsonb NOT NULL,
        expires_at timestamptz NOT NULL
    );

    CREATE TABLE invites (
        token_hash text PRIMARY KEY,
        user_id    integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        expires_at timestamptz NOT NULL,
        used_at    timestamptz
    );
    """,
    # 2: leads (from the Airtable "VA Leads" base), stores, brands
    """
    CREATE TABLE stores (
        name        text PRIMARY KEY,
        can_source  boolean NOT NULL DEFAULT false,
        airtable_id text UNIQUE,
        created_at  timestamptz NOT NULL DEFAULT now(),
        updated_at  timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE brands (
        name        text PRIMARY KEY,
        can_source  boolean NOT NULL DEFAULT false,
        airtable_id text UNIQUE,
        created_at  timestamptz NOT NULL DEFAULT now(),
        updated_at  timestamptz NOT NULL DEFAULT now()
    );

    CREATE TABLE leads (
        id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        airtable_id      text UNIQUE,
        asin             text,
        lead_date        date,
        product_name     text,
        sourced_by       text,
        stores           text[] NOT NULL DEFAULT '{}',
        brands           text[] NOT NULL DEFAULT '{}',
        store_link       text,
        cost             numeric(12,2),
        promo_code       text,
        va_notes         text,
        feedback         text,
        buy_qty          integer,
        qty_ordered      integer,
        buyer_notes      text,
        lead_score_band  integer,
        lead_score_roi   numeric(8,4),
        lead_score_notes text,
        claude_buy_qty   integer,
        claude_buy_note  text,
        replen           boolean NOT NULL DEFAULT false,
        extra            jsonb NOT NULL DEFAULT '{}',
        created_at       timestamptz NOT NULL DEFAULT now(),
        updated_at       timestamptz NOT NULL DEFAULT now(),
        created_by       integer REFERENCES users(id) ON DELETE SET NULL,
        updated_by       integer REFERENCES users(id) ON DELETE SET NULL,
        expected_spend   numeric(14,2) GENERATED ALWAYS AS (cost * buy_qty) STORED,
        actual_spend     numeric(14,2) GENERATED ALWAYS AS (cost * qty_ordered) STORED,
        left_to_buy      integer GENERATED ALWAYS AS (buy_qty - qty_ordered) STORED
    );
    CREATE INDEX leads_date_idx   ON leads (lead_date DESC NULLS LAST, created_at DESC);
    CREATE INDEX leads_asin_idx   ON leads (upper(asin));
    CREATE INDEX leads_stores_idx ON leads USING gin (stores);
    CREATE INDEX leads_brands_idx ON leads USING gin (brands);
    CREATE INDEX audit_log_entity_idx ON audit_log (entity_id, at DESC);

    INSERT INTO settings (key, value) VALUES
      ('leads_mode', '"mirror"'),
      ('bonus_rate', '0.012'),
      ('bonus_sourcer', '"Ariane"'),
      ('sourcers', '["Ariane", "Nick"]');
    """,
    # 3: fields edited on the site are never overwritten by the Airtable copy
    """
    ALTER TABLE leads ADD COLUMN local_edits text[] NOT NULL DEFAULT '{}';
    """,
    # 4: leads deleted on the site that came from Airtable; the copy skips them
    """
    CREATE TABLE lead_tombstones (
        airtable_id text PRIMARY KEY,
        deleted_at  timestamptz NOT NULL DEFAULT now(),
        user_id     integer REFERENCES users(id) ON DELETE SET NULL
    );
    """,
    # 5: one-time cleanup of the completely blank item lines the first "+ Items" button saved (Oct 29, 2026 evening)
    """
    WITH gone AS (
        DELETE FROM order_items
        WHERE created_at >= '2026-10-30 02:40+00' AND created_at < '2026-10-30 05:00+00'
          AND COALESCE(asin, '') = '' AND COALESCE(product_title, '') = '' AND COALESCE(shade, '') = ''
          AND COALESCE(set_type, '') = '' AND cost_per_unit IS NULL
        RETURNING *
    ), logged AS (
        INSERT INTO audit_log (source, action, entity, entity_id, order_id, before)
        SELECT 'system', 'delete', 'item', id, order_id, to_jsonb(gone) - 'order_id' FROM gone
    )
    UPDATE orders SET updated_at = now() WHERE id IN (SELECT order_id FROM gone);
    """,
    # 6: fix the spelling of Ariane's user name (Nick, Oct 29, 2026)
    """
    UPDATE users SET name = 'Ariane' WHERE name = 'Araine';
    """,
    # 7: lines sent to the PrepOS (Network Prep) API, and which order items each line covered
    """
    CREATE TABLE prepos_sends (
        id          bigserial PRIMARY KEY,
        batch       uuid NOT NULL,
        sent_at     timestamptz NOT NULL DEFAULT now(),
        send_day    date NOT NULL,
        kind        text NOT NULL,
        user_id     integer REFERENCES users(id) ON DELETE SET NULL,
        asin        text NOT NULL,
        title       text,
        qty         integer NOT NULL,
        unit_cost   numeric(12,2),
        sell        numeric(12,2),
        supplier    text,
        order_refs  text,
        first_date  date,
        last_date   date,
        status      text NOT NULL,
        response    jsonb
    );
    CREATE INDEX prepos_sends_day_idx ON prepos_sends (send_day, asin);
    CREATE TABLE prepos_sent_items (
        item_id uuid PRIMARY KEY,
        send_id bigint NOT NULL REFERENCES prepos_sends(id) ON DELETE CASCADE
    );
    INSERT INTO settings (key, value) VALUES ('prepos_start', '"2026-10-29"'), ('prepos_lag_days', '2')
    ON CONFLICT (key) DO NOTHING;
    """,
    # 8: pack set types (sent to PrepOS as Multi-Pack) and the pack size on sent lines
    """
    INSERT INTO set_types (name) VALUES ('2-pack'), ('3-pack'), ('4-pack'), ('5-pack'), ('6-pack') ON CONFLICT DO NOTHING;
    ALTER TABLE prepos_sends ADD COLUMN multipack integer;
    """,
    # 9: per-person tabs (owners see everything). Existing users keep the tabs they could already see.
    """
    ALTER TABLE users ADD COLUMN tabs text[] NOT NULL DEFAULT '{}';
    UPDATE users SET tabs = ARRAY['leads','orders','stores','prepos'] WHERE role <> 'owner';
    """,
    # 10: documents written by the scheduled analysis runs (Inventory health etc.), same paths as the old Inventory Hub db
    """
    CREATE TABLE hub_docs (
        path       text PRIMARY KEY,
        data       jsonb NOT NULL,
        version    integer NOT NULL DEFAULT 1,
        updated_at timestamptz NOT NULL DEFAULT now()
    );
    """,    # 11: Left to buy = Buy qty until something is entered in Ordered (Nick, Oct 30 2026); was NULL while Ordered was blank
    """
    ALTER TABLE leads DROP COLUMN left_to_buy;
    ALTER TABLE leads ADD COLUMN left_to_buy integer GENERATED ALWAYS AS (buy_qty - COALESCE(qty_ordered, 0)) STORED;
    """,    # 12: one "Single" (items had both "single" and "Single"), fixed order of set types, no 6-pack (Nick, Oct 30 2026)
    """
    ALTER TABLE set_types ADD COLUMN position integer NOT NULL DEFAULT 100;
    DELETE FROM set_types WHERE lower(name) IN ('single', '6-pack');
    INSERT INTO set_types (name, position) VALUES ('Single', 1), ('Split set', 2), ('Bundle', 7) ON CONFLICT (name) DO NOTHING;
    UPDATE set_types SET position = CASE lower(name) WHEN 'split set' THEN 2 WHEN '2-pack' THEN 3 WHEN '3-pack' THEN 4
        WHEN '4-pack' THEN 5 WHEN '5-pack' THEN 6 WHEN 'bundle' THEN 7 ELSE position END;
    UPDATE order_items i SET set_type = t.name FROM set_types t
        WHERE lower(btrim(i.set_type)) = lower(t.name) AND i.set_type IS DISTINCT FROM t.name;
    """,    # 13: which lead an order item came from (Create order on Leads); its qty is added to / taken off the lead's Ordered
    """
    ALTER TABLE order_items ADD COLUMN lead_id uuid REFERENCES leads(id) ON DELETE SET NULL;
    CREATE INDEX order_items_lead_idx ON order_items (lead_id) WHERE lead_id IS NOT NULL;
    """,    # 14: hazmat flags per ASIN from Keepa (see app/hazmat.py)
    """
    CREATE TABLE asin_flags (
        asin        text PRIMARY KEY,
        hazmat      boolean NOT NULL,
        hazmat_info jsonb NOT NULL DEFAULT '[]',
        fba_ever    boolean NOT NULL,
        amazon_ever boolean NOT NULL,
        level       text NOT NULL,
        title       text,
        checked_at  timestamptz NOT NULL DEFAULT now()
    );
    """,    # 15: Amazon's own FBA eligibility per ASIN (app/sellable.py); Keepa hazmat fields become optional
    """
    ALTER TABLE asin_flags ALTER COLUMN hazmat DROP NOT NULL, ALTER COLUMN fba_ever DROP NOT NULL,
        ALTER COLUMN amazon_ever DROP NOT NULL, ALTER COLUMN level DROP NOT NULL, ALTER COLUMN checked_at DROP NOT NULL;
    ALTER TABLE asin_flags ADD COLUMN fba_eligible boolean, ADD COLUMN fba_reasons text[] NOT NULL DEFAULT '{}',
        ADD COLUMN fba_checked_at timestamptz;
    """,    # 16: Amazon Transparency enrollment per ASIN, from Amazon's emails (app/transparency.py)
    """
    CREATE TABLE transparency_notices (
        asin           text NOT NULL,
        ref            text NOT NULL,
        kind           text NOT NULL CHECK (kind IN ('enrolled', 'rejected')),
        email_date     date,
        effective_date date,
        units_rejected integer,
        title          text,
        source         text NOT NULL DEFAULT 'email',
        added_at       timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (asin, ref)
    );
    """,    # 17: also "removed": Amazon removed the listing / set the inventory aside for missing Transparency codes
    """
    ALTER TABLE transparency_notices DROP CONSTRAINT transparency_notices_kind_check;
    ALTER TABLE transparency_notices ADD CONSTRAINT transparency_notices_kind_check CHECK (kind IN ('enrolled', 'rejected', 'removed'));
    """,    # 18: Keepa brand per ASIN, and the brands of Transparency ASINs (Hub lead brands + Keepa brand), so leads of the
            #     same brand get a warning (Nick, Oct 30 2026)
    r"""
    ALTER TABLE asin_flags ADD COLUMN brand text, ADD COLUMN brand_checked_at timestamptz;
    CREATE FUNCTION brand_key(t text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
        SELECT NULLIF(regexp_replace(regexp_replace(regexp_replace(lower(COALESCE(t, '')), '&', 'and', 'g'),
               '\m(the|beauty|cosmetics|skincare|new york)\M', ' ', 'g'), '[^a-z0-9]', '', 'g'), '')
    $$;
    CREATE VIEW transparency_brands AS
        SELECT DISTINCT t.asin, k.key, k.name FROM (SELECT DISTINCT asin FROM transparency_notices) t
        CROSS JOIN LATERAL (
            SELECT brand_key(b) AS key, b AS name FROM leads l, unnest(l.brands) b WHERE upper(btrim(l.asin)) = t.asin
            UNION SELECT brand_key(f.brand), f.brand FROM asin_flags f WHERE f.asin = t.asin
        ) k WHERE length(k.key) >= 3;
    """,    # 19: index for the ASIN lookups the Transparency brand view and warning popups use (240 ms -> 8 ms per request)
    """
    CREATE INDEX IF NOT EXISTS leads_asin_trim_idx ON leads (upper(btrim(asin)));
    ANALYZE leads;
    """,    # 20: can Nick's account list the ASIN at all (SP-API listing restrictions; app/sellable.py)
    """
    ALTER TABLE asin_flags ADD COLUMN list_ok boolean, ADD COLUMN list_reasons jsonb NOT NULL DEFAULT '[]',
        ADD COLUMN list_checked_at timestamptz;
    """,    # 21: lead sets (split sets): leads grouped by hand stay together when the list is sorted or filtered
    """
    CREATE TABLE lead_sets (
        id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        name       text,
        created_at timestamptz NOT NULL DEFAULT now(),
        created_by integer
    );
    ALTER TABLE leads ADD COLUMN set_id uuid REFERENCES lead_sets(id) ON DELETE SET NULL;
    CREATE INDEX leads_set_idx ON leads (set_id) WHERE set_id IS NOT NULL;
    """,    # 22: when a lead was last scored (shown next to its Lead Score). Set by Score now, the engine, and any score change.
    """
    ALTER TABLE leads ADD COLUMN lead_score_at timestamptz;
    UPDATE leads l SET lead_score_at = a.at
      FROM (SELECT entity_id, max(at) AS at FROM audit_log WHERE entity = 'lead' AND after ? 'lead_score_band' GROUP BY entity_id) a
     WHERE a.entity_id = l.id AND l.lead_score_band IS NOT NULL;
    CREATE FUNCTION leads_stamp_score() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'INSERT' THEN
        IF NEW.lead_score_band IS NOT NULL AND NEW.lead_score_at IS NULL THEN NEW.lead_score_at := now(); END IF;
      ELSIF (NEW.lead_score_band, NEW.lead_score_roi, NEW.lead_score_notes) IS DISTINCT FROM (OLD.lead_score_band, OLD.lead_score_roi, OLD.lead_score_notes)
            AND NEW.lead_score_at IS NOT DISTINCT FROM OLD.lead_score_at THEN
        NEW.lead_score_at := now();
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER leads_stamp_score BEFORE INSERT OR UPDATE ON leads FOR EACH ROW EXECUTE FUNCTION leads_stamp_score();
    """,    # 23: time clock (app/timeclock.py). People can be linked to a Hub login; one open entry per person.
            #     Everyone who isn't an owner gets the new Time clock tab so they can clock in (Nick, Nov 2 2026).
    """
    CREATE TABLE tc_people (
        id         serial PRIMARY KEY,
        name       text NOT NULL,
        user_id    integer UNIQUE REFERENCES users(id) ON DELETE SET NULL,
        rate       numeric(8,2),
        active     boolean NOT NULL DEFAULT true,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE UNIQUE INDEX tc_people_name_idx ON tc_people (lower(name));
    CREATE TABLE time_entries (
        id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        person_id  integer NOT NULL REFERENCES tc_people(id) ON DELETE CASCADE,
        clock_in   timestamptz NOT NULL,
        clock_out  timestamptz,
        note       text NOT NULL DEFAULT '',
        source     text NOT NULL DEFAULT 'clock',
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT time_entries_check CHECK (clock_out IS NULL OR clock_out >= clock_in)
    );
    CREATE UNIQUE INDEX time_entries_open_idx ON time_entries (person_id) WHERE clock_out IS NULL;
    CREATE INDEX time_entries_person_idx ON time_entries (person_id, clock_in);
    CREATE TABLE tc_adjustments (
        id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        person_id  integer NOT NULL REFERENCES tc_people(id) ON DELETE CASCADE,
        week_start date NOT NULL,
        label      text NOT NULL,
        amount     numeric(10,2) NOT NULL,
        source     text NOT NULL DEFAULT 'manual',
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX tc_adjustments_idx ON tc_adjustments (person_id, week_start);
    UPDATE users SET tabs = array_append(tabs, 'timeclock') WHERE role <> 'owner' AND NOT ('timeclock' = ANY(tabs));
    """,    # 24: order confirmation emails, found by searching Nick's mailboxes for the order ID (a scheduled run posts the
            #     results through the engine API). Changing the order ID clears the result so it's checked again.
    """
    ALTER TABLE orders ADD COLUMN confirm_found boolean, ADD COLUMN confirm_checked_at timestamptz, ADD COLUMN confirm_info jsonb;
    CREATE FUNCTION orders_reset_confirm() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NEW.order_ref IS DISTINCT FROM OLD.order_ref THEN
        NEW.confirm_found := NULL; NEW.confirm_checked_at := NULL; NEW.confirm_info := NULL;
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER orders_reset_confirm BEFORE UPDATE OF order_ref ON orders FOR EACH ROW EXECUTE FUNCTION orders_reset_confirm();
    """,    # 25: canceled orders take their units back off the lead's Ordered (so Left to buy goes back up), with a note on
            #     the lead card. One row per order item, so it never happens twice (Nick, Nov 3 2026).
    """
    CREATE TABLE lead_cancellations (
        item_id    uuid PRIMARY KEY,
        order_id   uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        lead_id    uuid REFERENCES leads(id) ON DELETE CASCADE,
        asin       text,
        qty        integer NOT NULL DEFAULT 0,
        store      text,
        order_ref  text,
        order_date date,
        reason     text,
        at         timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX lead_cancellations_lead_idx ON lead_cancellations (lead_id);
    """,    # 26: Tasks tab: to-dos for Nick, typed in by hand or added by the Hub (e.g. "remove a canceled order's units
            #     from PrepOS"). key = dedupe key for tasks the Hub adds, so each one is created once and kept up to date.
    """
    CREATE TABLE tasks (
        id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        title      text NOT NULL,
        details    text NOT NULL DEFAULT '',
        status     text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
        kind       text NOT NULL DEFAULT 'manual',
        key        text UNIQUE,
        link       text,
        due        date,
        created_at timestamptz NOT NULL DEFAULT now(),
        created_by integer REFERENCES users(id) ON DELETE SET NULL,
        updated_at timestamptz NOT NULL DEFAULT now(),
        done_at    timestamptz,
        done_by    integer REFERENCES users(id) ON DELETE SET NULL
    );
    CREATE INDEX tasks_status_idx ON tasks (status, created_at DESC);
    """,    # 27: daily summary of Nick's Amazon emails, written by a scheduled run (shown on the Inbox & tasks tab)
    """
    CREATE TABLE amazon_digests (
        day        date PRIMARY KEY,
        data       jsonb NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now()
    );
    """,    # 28: recurring tasks (daily / weekdays / weekly / monthly). The Hub adds each one to the task list on the days
            #     it's due; an unfinished one carries over instead of piling up. Seeded with Nick's daily Amazon routine.
    """
    CREATE TABLE task_templates (
        id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        title      text NOT NULL,
        details    text NOT NULL DEFAULT '',
        freq       text NOT NULL DEFAULT 'daily' CHECK (freq IN ('daily', 'weekdays', 'weekly', 'monthly')),
        days       integer[] NOT NULL DEFAULT '{}',
        monthday   integer,
        position   integer NOT NULL DEFAULT 0,
        active     boolean NOT NULL DEFAULT true,
        created_at timestamptz NOT NULL DEFAULT now(),
        created_by integer REFERENCES users(id) ON DELETE SET NULL
    );
    ALTER TABLE tasks ADD COLUMN template_id uuid REFERENCES task_templates(id) ON DELETE SET NULL,
                      ADD COLUMN for_date date, ADD COLUMN position integer;
    CREATE UNIQUE INDEX tasks_template_day_idx ON tasks (template_id, for_date) WHERE template_id IS NOT NULL;
    INSERT INTO task_templates (title, position) VALUES
        ('Address buyer messages', 1), ('Remove negative feedback', 2), ('Request Amazon disbursement', 3),
        ('Turn on repricer for new products', 4), ('Check account health', 5);
    """,    # 29: Nick's Monday tasks (Nov 3, 2026)
    """
    INSERT INTO task_templates (title, freq, days, position) VALUES
        ('Check stranded inventory', 'weekly', '{0}', 11), ('Pay credit cards', 'weekly', '{0}', 12),
        ('Pay out Chase Ink cashback', 'weekly', '{0}', 13), ('Pay out Fluz', 'weekly', '{0}', 14),
        ('Pay Abby', 'weekly', '{0}', 15), ('Pay Ma', 'weekly', '{0}', 16), ('Pay Huntington loan', 'weekly', '{0}', 17);
    """,    # 30: Nick doesn't want tasks made from his email (Nov 3, 2026): remove the ones the email summary added
    """
    DELETE FROM tasks WHERE kind = 'amazon_email';
    """,    # 31: leads' products added to Nick's Amazon catalog when a Buy qty is entered (app/catalog.py)
    """
    CREATE TABLE catalog_adds (
        asin           text PRIMARY KEY,
        status         text NOT NULL,             -- listed (already on his account) / added (the Hub listed it) / failed
        sku            text,
        added_by_hub   boolean NOT NULL DEFAULT false,
        issues         jsonb NOT NULL DEFAULT '[]',
        listing_status jsonb,
        error          text,
        rechecks       integer NOT NULL DEFAULT 0,
        created_at     timestamptz NOT NULL DEFAULT now(),
        checked_at     timestamptz
    );
    """,    # 32: listings the Hub adds get a price: Buy Box + 10% (Nick, Nov 3 2026)
    """
    ALTER TABLE catalog_adds ADD COLUMN price numeric(10,2), ADD COLUMN price_tried_at timestamptz;
    """,    # 33: "Generic" brand warning (Nick, Nov 3 2026: he can never send in generic ASINs). Amazon's own brand for the
            #     ASIN (SP-API catalog) is cached next to Keepa's; generic brands are left out of Transparency brand matching.
    r"""
    ALTER TABLE asin_flags ADD COLUMN amz_brand text, ADD COLUMN amz_brand_checked_at timestamptz;
    CREATE FUNCTION is_generic_brand(t text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
        SELECT COALESCE(regexp_replace(lower(COALESCE(t, '')), '[^a-z0-9]', '', 'g')
               IN ('generic', 'unbranded', 'nobrand', 'genericbrand', 'genericunbranded', 'brandgeneric'), false)
    $$;
    CREATE OR REPLACE VIEW transparency_brands AS
        SELECT DISTINCT t.asin, k.key, k.name FROM (SELECT DISTINCT asin FROM transparency_notices) t
        CROSS JOIN LATERAL (
            SELECT brand_key(b) AS key, b AS name FROM leads l, unnest(l.brands) b WHERE upper(btrim(l.asin)) = t.asin
            UNION SELECT brand_key(f.brand), f.brand FROM asin_flags f WHERE f.asin = t.asin
        ) k WHERE length(k.key) >= 3 AND NOT is_generic_brand(k.name);
    """,    # 34: catalog adds run only when a lead's Buy qty is changed to more than 0 (Nick, Nov 4 2026), not by scanning
            #     recent leads. A trigger queues the ASIN; the catalog loop checks Amazon and adds it only if it isn't listed.
    r"""
    CREATE TABLE catalog_queue (
        asin       text PRIMARY KEY,
        lead_id    uuid,
        queued_at  timestamptz NOT NULL DEFAULT now(),
        attempts   integer NOT NULL DEFAULT 0,
        next_try   timestamptz NOT NULL DEFAULT now()
    );
    CREATE FUNCTION queue_catalog_add() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE a text := upper(btrim(COALESCE(NEW.asin, '')));
    BEGIN
        IF COALESCE(NEW.buy_qty, 0) > 0 AND a ~ '^[A-Z0-9]{10}$'
           AND (TG_OP = 'INSERT' OR COALESCE(OLD.buy_qty, 0) <= 0 OR upper(btrim(COALESCE(OLD.asin, ''))) <> a) THEN
            INSERT INTO catalog_queue (asin, lead_id) VALUES (a, NEW.id)
            ON CONFLICT (asin) DO UPDATE SET lead_id = EXCLUDED.lead_id, queued_at = now(), next_try = now(), attempts = 0;
        END IF;
        RETURN NEW;
    END $$;
    CREATE TRIGGER leads_catalog_queue AFTER INSERT OR UPDATE OF buy_qty, asin ON leads
        FOR EACH ROW EXECUTE FUNCTION queue_catalog_add();
    """,    # 35: Commissions page (Nick, Nov 4 2026): Ariane is paid 1% of actual spend on leads he sourced and added himself.
            #     Leads someone else added don't count, even when he sourced that product earlier.
    r"""
    UPDATE settings SET value = '0.01' WHERE key = 'bonus_rate';
    UPDATE users SET tabs = array_append(tabs, 'commissions')
     WHERE role <> 'owner' AND NOT ('commissions' = ANY(tabs))
       AND lower(name) = lower((SELECT value #>> '{}' FROM settings WHERE key = 'bonus_sourcer'));
    """,    # 36: Commissions report starts Oct 19, 2026 (Nick, Nov 4 2026)
    """
    INSERT INTO settings (key, value) VALUES ('commission_start', '"2026-10-19"') ON CONFLICT (key) DO NOTHING;
    """,    # 37: Commissions: the owner ticks off each week once it's been paid (Nick, Nov 4 2026). amount = what it was then.
    """
    CREATE TABLE commission_payments (
        sourcer  text NOT NULL,
        week     date NOT NULL,
        amount   numeric(12,2),
        paid_at  timestamptz NOT NULL DEFAULT now(),
        paid_by  integer REFERENCES users(id) ON DELETE SET NULL,
        PRIMARY KEY (sourcer, week)
    );
    """,    # 38: order bonus for a day (Nick, Nov 4 2026: Abby gets $5 for every $1,000 she orders today)
    """
    INSERT INTO settings (key, value) VALUES
      ('order_bonus', '[{"user": "Abby", "date": "2026-11-04", "per": 1000, "pay": 5}]')
    ON CONFLICT (key) DO NOTHING;
    """,    # 39: daily tasks for IP complaints and authenticity complaints, linked to Nick's chat where he works on them
            #     (Nick, Nov 4 2026). Recurring tasks can carry a link.
    """
    ALTER TABLE task_templates ADD COLUMN link text;
    INSERT INTO task_templates (title, details, link, position) VALUES
      ('Address IP complaints', 'Open IP / counterfeit / trademark notices: build or resubmit appeal packets, check deadlines.',
       'https://claude.ai/chat/afbaf7d4-c5d4-46e8-9807-3b77589a51a7', 6),
      ('Address authenticity customer complaints', 'Product authenticity complaints from customers: review and respond.',
       'https://claude.ai/chat/afbaf7d4-c5d4-46e8-9807-3b77589a51a7', 7);
    """,    # 40: one task per specific violation instead (Nick, Nov 4 2026): IP complaints and product-authenticity customer
            #     complaints, from Account Health and from new Amazon notice emails. The two general daily tasks are paused.
    """
    UPDATE task_templates SET active = false WHERE title IN ('Address IP complaints', 'Address authenticity customer complaints');
    DELETE FROM tasks t USING task_templates x WHERE t.template_id = x.id AND t.status = 'open'
       AND x.title IN ('Address IP complaints', 'Address authenticity customer complaints');
    INSERT INTO settings (key, value) VALUES ('violation_chat_url', '"https://claude.ai/chat/afbaf7d4-c5d4-46e8-9807-3b77589a51a7"')
    ON CONFLICT (key) DO NOTHING;
    """,    # 41: Ariane's commission is 1.2% (Nick, Nov 4 2026)
    """
    UPDATE settings SET value = '0.012' WHERE key = 'bonus_rate';
    """,    # 42: Reimbursements page (Nick, Nov 4 2026): inbound shipments with missing units, by plan (app/inbound.py)
    """
    CREATE TABLE inbound_shipments (
        shipment_id    text PRIMARY KEY,
        name           text,
        plan_key       text,
        plan_created   date,
        fc             text,
        status         text,
        closed_seen_at timestamptz,
        first_receipt  date,
        last_receipt   date,
        items_at       timestamptz,
        updated_at     timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX inbound_shipments_plan_idx ON inbound_shipments (plan_key);
    CREATE TABLE inbound_items (
        shipment_id text NOT NULL,
        sku         text NOT NULL,
        fnsku       text,
        shipped     integer NOT NULL DEFAULT 0,
        received    integer NOT NULL DEFAULT 0,
        PRIMARY KEY (shipment_id, sku)
    );
    CREATE TABLE inbound_skus (sku text PRIMARY KEY, asin text, fnsku text, title text);
    CREATE TABLE inbound_reimb (
        reimbursement_id text NOT NULL,
        sku              text NOT NULL,
        fnsku text, asin text, case_id text, reason text, approval_date date, amount numeric(12,2),
        qty_cash integer, qty_inv integer, title text,
        PRIMARY KEY (reimbursement_id, sku)
    );
    CREATE INDEX inbound_reimb_case_idx ON inbound_reimb (case_id);
    CREATE TABLE inbound_cases (
        shipment_id text PRIMARY KEY,
        case_id     text,
        status      text NOT NULL DEFAULT 'pending',
        opened      date,
        decided     date,
        data        jsonb NOT NULL DEFAULT '{}'::jsonb,
        updated_at  timestamptz NOT NULL DEFAULT now()
    );
    INSERT INTO settings (key, value) VALUES
      ('reimb_chat_url', '"https://claude.ai/chat/5017fbab-e53b-42d0-ba5e-a97636114bb7"'),
      ('reimb_window_days', '70')
    ON CONFLICT (key) DO NOTHING;
    """,    # 43: lost inbound is claimable up to 9 months after delivery (Nick, Nov 4 2026)
    """
    INSERT INTO settings (key, value) VALUES ('reimb_window_months', '9') ON CONFLICT (key) DO NOTHING;
    """,    # 44: Seller Central's own discrepancy numbers per shipment (Nick, Nov 4 2026: the Hub must match Seller Central)
    """
    CREATE TABLE IF NOT EXISTS inbound_sc (
      shipment_id text PRIMARY KEY,
      msg text,
      rows jsonb NOT NULL DEFAULT '[]'::jsonb,
      total int,
      fetched_at timestamptz NOT NULL DEFAULT now()
    );
    """,    # 45: tick boxes / "move to tasks" on the Inbox's Amazon email bullets (Nick, Nov 5 2026)
    """
    CREATE TABLE IF NOT EXISTS digest_marks (
      day date NOT NULL,
      key text NOT NULL,
      done boolean NOT NULL DEFAULT false,
      task_id uuid,
      by_user int,
      at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (day, key)
    );
    """,    # 46: reopen the task that the bullet tick closed by mistake (Nov 5 2026, "Liability insurance overdue")
    """
    UPDATE tasks SET status='open', done_at=NULL, done_by=NULL WHERE id='1984b6e3-b894-4a44-8f13-4f6e3e3581ef' AND status='done';
    """,    # 47: the current Sephora sale, for the repeated-ASIN flag on leads (Nick, Nov 5 2026)
    """
    INSERT INTO settings (key, value) VALUES ('sephora_sale', '{"name": "Sephora Savings Event, Fall 2026", "start": "2026-10-30", "end": "2026-11-09"}')
    ON CONFLICT (key) DO NOTHING;
    """,    # 48: Profit page — Amazon finance events by day, units per SKU, unit costs, FX (Nick, Nov 8 2026)
    """
    CREATE TABLE IF NOT EXISTS fin_days (
      day date PRIMARY KEY, pulled_at timestamptz NOT NULL DEFAULT now(), pages int, events int, complete boolean NOT NULL DEFAULT false
    );
    CREATE TABLE IF NOT EXISTS fin_agg (
      day date NOT NULL, currency text NOT NULL, line text NOT NULL, detail text NOT NULL, amount numeric(14,2) NOT NULL
    );
    CREATE INDEX IF NOT EXISTS fin_agg_day ON fin_agg (day);
    CREATE TABLE IF NOT EXISTS fin_units (
      day date NOT NULL, marketplace text NOT NULL, sku text NOT NULL, shipped int NOT NULL DEFAULT 0, refunded int NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS fin_units_day ON fin_units (day);
    CREATE TABLE IF NOT EXISTS sku_costs (
      sku text NOT NULL, as_of date NOT NULL, source text NOT NULL, cost numeric(12,4) NOT NULL, asin text,
      PRIMARY KEY (sku, as_of, source)
    );
    CREATE INDEX IF NOT EXISTS sku_costs_sku_asof ON sku_costs (sku, as_of);
    CREATE TABLE IF NOT EXISTS sku_asin (sku text PRIMARY KEY, asin text NOT NULL);
    CREATE TABLE IF NOT EXISTS fx_rates (day date NOT NULL, currency text NOT NULL, usd numeric(14,8) NOT NULL, PRIMARY KEY (day, currency));
    """,    # 49: Profit page — inventory written off (lost / damaged in Amazon warehouses) from the inventory ledger (Nick, Nov 8 2026)
    """
    CREATE TABLE IF NOT EXISTS inv_writeoff (day date NOT NULL, sku text NOT NULL, kind text NOT NULL, units int NOT NULL);
    CREATE INDEX IF NOT EXISTS inv_writeoff_day ON inv_writeoff (day);
    """,    # 50: Profit page — other income from QuickBooks (Chase / Amex card cash back), loaded by a daily task (Nick, Nov 8 2026)
    """
    CREATE TABLE IF NOT EXISTS profit_other (
        id text PRIMARY KEY, day date NOT NULL, kind text NOT NULL, amount numeric(12,2) NOT NULL,
        memo text, source text NOT NULL, loaded_at timestamptz NOT NULL DEFAULT now());
    CREATE INDEX IF NOT EXISTS profit_other_day ON profit_other (day);
    """,    # 51: bank and card transactions — statements (Dropbox PDFs) and QuickBooks rows, all stored (Nick, Nov 8 2026)
    """
    CREATE TABLE IF NOT EXISTS bank_statements (
        id text PRIMARY KEY, account text NOT NULL, bank text NOT NULL, last4 text NOT NULL, opened date, closed date NOT NULL,
        previous_balance numeric(14,2), new_balance numeric(14,2), n_rows int NOT NULL DEFAULT 0, rows_total numeric(14,2),
        expected_total numeric(14,2), ties boolean NOT NULL DEFAULT false, file text, dropbox_path text, content_hash text,
        loaded_at timestamptz NOT NULL DEFAULT now());
    CREATE TABLE IF NOT EXISTS bank_txns (
        id text PRIMARY KEY, account text NOT NULL, card text, day date NOT NULL, amount numeric(14,2) NOT NULL,
        description text, source text NOT NULL, statement_id text, qb_id text, qb_account_id text, category text, payee text,
        qb_type text, qb_state text, loaded_at timestamptz NOT NULL DEFAULT now());
    CREATE INDEX IF NOT EXISTS bank_txns_acct_day ON bank_txns (account, day);
    CREATE INDEX IF NOT EXISTS bank_txns_stmt ON bank_txns (statement_id);
    CREATE OR REPLACE VIEW bank_best AS
      SELECT t.* FROM bank_txns t
      WHERE t.source = 'statement'
         OR NOT EXISTS (SELECT 1 FROM bank_statements s WHERE s.account = t.account AND t.day BETWEEN s.opened AND s.closed);
    """,    # 52: inventory ledger rows that move units into, between and out of unsellable states, kept so the Profit page can
            # tell units Amazon destroyed that were never charged (Nick, Nov 9 2026)
    """
    CREATE TABLE IF NOT EXISTS inv_ledger (day date NOT NULL, sku text NOT NULL, event text NOT NULL, reason text NOT NULL,
        disp text NOT NULL, qty int NOT NULL, ref text NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS inv_ledger_day ON inv_ledger (day);
    """,    # 53: Sephora leads tab (Nov 2026; app/sephora.py): the Amazon ASIN <-> Sephora product catalog, the daily review
            #     queue of buy candidates the scheduled job finds, and a log of the job's runs (with the sale-watch result).
            #     match_ok / size_confirmed are Nick's answers and are never overwritten by the job.
    """
    CREATE TABLE IF NOT EXISTS sephora_catalog (
        asin           text NOT NULL,
        product_id     text NOT NULL,
        sku_id         text,
        brand          text,
        sephora_name   text,
        sephora_url    text,
        price_lo       numeric(12,2),
        price_hi       numeric(12,2),
        sale_price     numeric(12,2),
        on_sale        boolean DEFAULT false,
        needs_size     boolean DEFAULT false,
        size_guess     text,
        size_confirmed text CHECK (size_confirmed IN ('lo', 'hi')),
        confidence     text,
        match_reason   text,
        sellable       text,
        shade          text,
        amazon_title   text,
        buybox         numeric(12,2),
        fba_low        numeric(12,2),
        bb_avg90       numeric(12,2),
        referral_pct   numeric,
        fba_fee        numeric(12,2),
        monthly_sold   integer,
        offers_fba     integer,
        amazon_on      boolean,
        roi_now        numeric,
        roi_avg90      numeric,
        watch_price    numeric(12,2),
        match_ok       boolean,
        marked_by      text,
        marked_at      timestamptz,
        active         boolean NOT NULL DEFAULT true,
        extra          jsonb NOT NULL DEFAULT '{}',
        created_at     timestamptz NOT NULL DEFAULT now(),
        updated_at     timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (asin, product_id)
    );
    CREATE INDEX IF NOT EXISTS sephora_catalog_brand_idx ON sephora_catalog (lower(brand));
    CREATE INDEX IF NOT EXISTS sephora_catalog_pid_idx ON sephora_catalog (product_id);
    CREATE TABLE IF NOT EXISTS sephora_candidates (
        id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        asin                text NOT NULL,
        product_id          text NOT NULL,
        found_on            date NOT NULL,
        reason              text NOT NULL,
        cost                numeric(12,2),
        price_basis         text,
        buybox              numeric(12,2),
        roi_now             numeric,
        lead_score_band     integer,
        lead_score_pred_roi numeric,
        lead_score_notes    text,
        note                text,
        status              text NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'approved', 'rejected', 'expired')),
        reject_reason       text,
        decided_by          text,
        decided_at          timestamptz,
        lead_id             uuid REFERENCES leads(id) ON DELETE SET NULL,
        created_at          timestamptz NOT NULL DEFAULT now(),
        updated_at          timestamptz NOT NULL DEFAULT now(),
        UNIQUE (asin, found_on)
    );
    CREATE INDEX IF NOT EXISTS sephora_candidates_status_idx ON sephora_candidates (status, found_on DESC);
    CREATE INDEX IF NOT EXISTS sephora_candidates_key_idx ON sephora_candidates (asin, product_id);
    CREATE TABLE IF NOT EXISTS sephora_runs (
        id           bigserial PRIMARY KEY,
        kind         text NOT NULL,
        at           timestamptz NOT NULL DEFAULT now(),
        counts       jsonb NOT NULL DEFAULT '{}',
        sale_checked boolean NOT NULL DEFAULT false,
        sale         jsonb
    );
    CREATE INDEX IF NOT EXISTS sephora_runs_kind_idx ON sephora_runs (kind, at DESC);
    """,
    # System map page (Nov 10 2026): when each engine API route / the Claude connector was last called, and how it went
    """
    CREATE TABLE IF NOT EXISTS engine_calls (
        method      text NOT NULL,
        path        text NOT NULL,
        n           bigint NOT NULL DEFAULT 0,
        n_err       bigint NOT NULL DEFAULT 0,
        last_at     timestamptz,
        last_status int,
        last_ok_at  timestamptz,
        last_err_at timestamptz,
        since       timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (method, path)
    );
    """,
    # Gift cards page (Nov 10 2026): one row per gift card bought (Arbitrage Card orders first), balances filled in later
    """
    CREATE TABLE IF NOT EXISTS gift_cards (
        id                 bigserial PRIMARY KEY,
        source             text NOT NULL DEFAULT 'arbitragecard',
        order_ref          text,
        order_date         date,
        product            text,
        store              text,
        card_number        text NOT NULL,
        pin                text,
        face_value         numeric(12,2),
        price              numeric(12,2),
        cashback           numeric(12,2) NOT NULL DEFAULT 0,
        cost               numeric(12,2),
        balance            numeric(12,2),
        balance_checked_at timestamptz,
        status             text NOT NULL DEFAULT 'unknown',
        notes              text,
        updated_by         text,
        created_at         timestamptz NOT NULL DEFAULT now(),
        updated_at         timestamptz NOT NULL DEFAULT now(),
        UNIQUE (source, card_number)
    );
    CREATE INDEX IF NOT EXISTS gift_cards_date_idx ON gift_cards (order_date DESC);
    CREATE INDEX IF NOT EXISTS gift_cards_store_idx ON gift_cards (store);
    """,
    # Gift cards: what the source (Arbitrage Card export) says about each card, kept apart from balances Nick checks himself
    """
    ALTER TABLE gift_cards ADD COLUMN IF NOT EXISTS discount_pct numeric(6,2);
    ALTER TABLE gift_cards ADD COLUMN IF NOT EXISTS source_balance numeric(12,2);
    ALTER TABLE gift_cards ADD COLUMN IF NOT EXISTS source_status text;
    """,
    # Gift cards: what each card paid for, read from the stores' order emails (Kohl's shows "Gift Card x1234 -$315.00").
    # One row per (store, order, last 4, amount); matched to cards by store + last 4 digits. Nov 10 2026.
    """
    CREATE TABLE IF NOT EXISTS gift_card_uses (
      id bigserial PRIMARY KEY,
      store text NOT NULL,
      order_ref text NOT NULL,
      order_date date,
      last4 text NOT NULL,
      method text NOT NULL DEFAULT 'gift card',
      amount numeric(12,2) NOT NULL,
      mailbox text,
      created_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (store, order_ref, last4, amount)
    );
    CREATE INDEX IF NOT EXISTS gift_card_uses_l4_idx ON gift_card_uses (store, last4);
    ALTER TABLE gift_cards ADD COLUMN IF NOT EXISTS used_total numeric(12,2);
    ALTER TABLE gift_cards ADD COLUMN IF NOT EXISTS used_count int;
    ALTER TABLE gift_cards ADD COLUMN IF NOT EXISTS last_used date;
    ALTER TABLE gift_cards ADD COLUMN IF NOT EXISTS used_match text;
    """,
    """
    -- match_feedback: why a matched Amazon ASIN <-> Sephora product was wrong (Nick, Nov 11 2026). One row per mark,
    -- from the Sephora leads tab (candidate card or catalog) or the Sephora relist page. The Sephora jobs read it
    -- (GET /api/engine/sephora/feedback -> wrong_matches) and turn repeated reasons into match rules.
    CREATE TABLE IF NOT EXISTS match_feedback (
      id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      source        text NOT NULL,             -- candidate | catalog | relist
      asin          text NOT NULL,
      product_id    text,
      brand         text,
      sephora_name  text,
      sephora_url   text,
      amazon_title  text,
      tags          text[] NOT NULL DEFAULT '{}',
      note          text,
      correct_asin  text,
      list_path     text,                      -- relist doc path, for marks made on the relist page
      marked_by     text,
      created_at    timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS match_feedback_asin_idx ON match_feedback (asin);
    CREATE INDEX IF NOT EXISTS match_feedback_list_idx ON match_feedback (list_path);
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS wrong_tags text[];
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS wrong_note text;
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS correct_asin text;
    """,
    """
    -- Lead DB (Nov 11, 2026): the Sephora leads tab became Lead DB and will hold more stores. Every catalog pair and
    -- candidate says which store it's from (existing rows are Sephora). New stores use product ids like 'ulta:123'
    -- so they can't collide with Sephora's P-numbers. Indexes for a much bigger catalog.
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS store text NOT NULL DEFAULT 'Sephora';
    ALTER TABLE sephora_candidates ADD COLUMN IF NOT EXISTS store text NOT NULL DEFAULT 'Sephora';
    CREATE INDEX IF NOT EXISTS sephora_catalog_store_brand_idx ON sephora_catalog (store, lower(brand)) WHERE active;
    CREATE INDEX IF NOT EXISTS sephora_catalog_asin_idx ON sephora_catalog (asin);
    CREATE INDEX IF NOT EXISTS sephora_catalog_unchecked_idx ON sephora_catalog (lower(brand)) WHERE active AND match_ok IS NULL;
    CREATE INDEX IF NOT EXISTS sephora_candidates_store_idx ON sephora_candidates (store, status, found_on DESC);
    """,
    """
    -- catalog_history (Nov 11, 2026): every change to a Lead DB pair's store price, sale flag or Amazon numbers, so
    -- the store price on any past date can be rebuilt for Lead Score training (store prices can't be pulled later).
    -- Written by a trigger, so every code path that changes sephora_catalog is covered. One row per changed pair.
    CREATE TABLE IF NOT EXISTS catalog_history (
      id            bigserial PRIMARY KEY,
      at            timestamptz NOT NULL DEFAULT now(),
      store         text NOT NULL,
      asin          text NOT NULL,
      product_id    text NOT NULL,
      price_lo      numeric(10,2),
      price_hi      numeric(10,2),
      sale_price    numeric(10,2),
      on_sale       boolean,
      buybox        numeric(10,2),
      fba_low       numeric(10,2),
      bb_avg90      numeric(10,2),
      offers_fba    int,
      monthly_sold  int,
      amazon_on     boolean,
      roi_now       numeric(8,4),
      active        boolean
    );
    CREATE INDEX IF NOT EXISTS catalog_history_pair_idx ON catalog_history (asin, product_id, at);
    CREATE INDEX IF NOT EXISTS catalog_history_at_idx ON catalog_history (at);
    CREATE OR REPLACE FUNCTION catalog_history_log() RETURNS trigger AS $$
    BEGIN
      IF TG_OP = 'INSERT' OR
         (NEW.price_lo, NEW.price_hi, NEW.sale_price, NEW.on_sale, NEW.buybox, NEW.fba_low, NEW.bb_avg90, NEW.offers_fba,
          NEW.monthly_sold, NEW.amazon_on, NEW.roi_now, NEW.active)
         IS DISTINCT FROM
         (OLD.price_lo, OLD.price_hi, OLD.sale_price, OLD.on_sale, OLD.buybox, OLD.fba_low, OLD.bb_avg90, OLD.offers_fba,
          OLD.monthly_sold, OLD.amazon_on, OLD.roi_now, OLD.active) THEN
        INSERT INTO catalog_history (store, asin, product_id, price_lo, price_hi, sale_price, on_sale, buybox, fba_low, bb_avg90,
                                     offers_fba, monthly_sold, amazon_on, roi_now, active)
        VALUES (NEW.store, NEW.asin, NEW.product_id, NEW.price_lo, NEW.price_hi, NEW.sale_price, NEW.on_sale, NEW.buybox,
                NEW.fba_low, NEW.bb_avg90, NEW.offers_fba, NEW.monthly_sold, NEW.amazon_on, NEW.roi_now, NEW.active);
      END IF;
      RETURN NEW;
    END $$ LANGUAGE plpgsql;
    DROP TRIGGER IF EXISTS catalog_history_trg ON sephora_catalog;
    CREATE TRIGGER catalog_history_trg AFTER INSERT OR UPDATE ON sephora_catalog FOR EACH ROW EXECUTE FUNCTION catalog_history_log();
    -- starting point: today's values for every pair
    INSERT INTO catalog_history (store, asin, product_id, price_lo, price_hi, sale_price, on_sale, buybox, fba_low, bb_avg90,
                                 offers_fba, monthly_sold, amazon_on, roi_now, active)
    SELECT store, asin, product_id, price_lo, price_hi, sale_price, on_sale, buybox, fba_low, bb_avg90, offers_fba, monthly_sold,
           amazon_on, roi_now, active FROM sephora_catalog
     WHERE NOT EXISTS (SELECT 1 FROM catalog_history);
    """,
    """
    -- Keepa store for Lead Score training (Nov 11, 2026), written by the always-on collector (jobs/keepa_collector):
    -- keepa_raw: the latest full Keepa /product object per ASIN (history, Buy Box, offers with stock), gzipped JSON.
    --   Keepa history builds on itself, so only the latest copy is kept; it is replaced on every pull.
    -- keepa_snapshots: what Keepa can't give back later: who was selling, at what price, with how much stock, on the day.
    --   Small columns + the offers list (current price/stock per seller, no histories) gzipped. Split by month.
    CREATE TABLE IF NOT EXISTS keepa_raw (
      asin        text PRIMARY KEY,
      pulled_at   timestamptz NOT NULL,
      tokens      int,
      bytes       int,
      raw_gz      bytea NOT NULL
    );
    ALTER TABLE keepa_raw ALTER COLUMN raw_gz SET STORAGE EXTERNAL;   -- already gzipped: don't recompress
    CREATE INDEX IF NOT EXISTS keepa_raw_pulled_idx ON keepa_raw (pulled_at);
    CREATE TABLE IF NOT EXISTS keepa_snapshots (
      asin          text NOT NULL,
      pulled_at     timestamptz NOT NULL,
      buybox        numeric(10,2),
      buybox_seller text,
      buybox_fba    boolean,
      fba_low       numeric(10,2),
      new_low       numeric(10,2),
      amazon        numeric(10,2),
      offers_new    int,
      offers_fba    int,
      monthly_sold  int,
      sales_rank    int,
      rating        numeric(3,1),
      reviews       int,
      offers_gz     bytea,
      PRIMARY KEY (asin, pulled_at)
    ) PARTITION BY RANGE (pulled_at);
    CREATE INDEX IF NOT EXISTS keepa_snapshots_at_idx ON keepa_snapshots (pulled_at);
    CREATE TABLE IF NOT EXISTS keepa_snapshots_2026_11 PARTITION OF keepa_snapshots FOR VALUES FROM ('2026-11-01') TO ('2026-12-01');
    CREATE TABLE IF NOT EXISTS keepa_snapshots_2026_12 PARTITION OF keepa_snapshots FOR VALUES FROM ('2026-12-01') TO ('2027-01-01');
    -- the collector's heartbeat and counters (one row), for the System map and the Lead DB page
    CREATE TABLE IF NOT EXISTS keepa_collector_status (
      id          int PRIMARY KEY DEFAULT 1 CHECK (id = 1),
      beat_at     timestamptz,
      started_at  timestamptz,
      state       text,
      detail      jsonb NOT NULL DEFAULT '{}'
    );
    """,
    """
    -- Repricer price limits (Nick, Nov 12 2026): the one place min/max overrides live once Seller Snap is gone.
    -- The normal min is worked out by the repricer (12% ROI with Amazon's fees and the Hub cost); a row here overrides it
    -- (liquidation mins from the liquidation run, after Nick ticks them; or a manual min/max).
    CREATE TABLE IF NOT EXISTS price_limits (
      sku         text PRIMARY KEY,
      min_price   numeric(12,2),
      max_price   numeric(12,2),
      source      text NOT NULL,          -- liquidation | manual | seller_snap_seed
      note        text,
      approved_by text,
      updated_at  timestamptz NOT NULL DEFAULT now()
    );
    """,
    # Lead DB (Nick, Nov 17, 2026): the store size an ASIN matches. A multi-size product (1.2 / 1.7 / 3.4 oz) pairs with one
    # Amazon size; the pair keeps that size's SKU, label and price, so the link opens that size and ROI uses its price.
    """
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS store_sku_id text;
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS store_size text;
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS store_size_price numeric(12,2);
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS store_size_by text;
    ALTER TABLE sephora_catalog ADD COLUMN IF NOT EXISTS store_size_at timestamptz;
    """,
    # Lead DB (Nick, Nov 17, 2026): a lead rejected as "not in stock at Sephora" is watched, not snoozed. A Chrome run
    # reads the Sephora page each morning; when the SKU is back in stock the daily job may propose it again.
    """
    CREATE TABLE IF NOT EXISTS sephora_stock_watch (
      id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      candidate_id     uuid NOT NULL UNIQUE,
      asin             text NOT NULL,
      product_id       text NOT NULL,
      sku_id           text,
      status           text NOT NULL DEFAULT 'watching',   -- watching | restocked | stopped
      added_by         text,
      added_at         timestamptz NOT NULL DEFAULT now(),
      checks           integer NOT NULL DEFAULT 0,
      last_checked_at  timestamptz,
      last_in_stock    boolean,
      last_detail      text,
      restocked_at     timestamptz
    );
    CREATE INDEX IF NOT EXISTS sephora_stock_watch_status ON sephora_stock_watch (status, asin);
    """,
    # Lead DB (Nick, Nov 17, 2026): open candidates are re-priced every day; when ROI drops under 15% they expire with the reason.
    """
    ALTER TABLE sephora_candidates ADD COLUMN IF NOT EXISTS rechecked_at timestamptz;
    ALTER TABLE sephora_candidates ADD COLUMN IF NOT EXISTS expired_reason text;
    """,
    # Lead DB (Nick, Nov 17, 2026): Sephora's SKU list per product (sizes, shades, prices, stock) read from the product page in
    # Nick's Chrome. The page posts it here with a short-lived upload token, so the engine key never enters a store's page.
    """
    CREATE TABLE IF NOT EXISTS store_skus (
      store           text NOT NULL DEFAULT 'Sephora',
      product_id      text NOT NULL,
      variation_type  text,
      skus            jsonb NOT NULL,
      read_at         timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (store, product_id)
    );
    CREATE TABLE IF NOT EXISTS upload_tokens (
      token       text PRIMARY KEY,
      purpose     text NOT NULL,
      created_at  timestamptz NOT NULL DEFAULT now(),
      expires_at  timestamptz NOT NULL
    );
    """,
    # Reimbursements page, Recovery section (Nick, Nov 18 2026): keep which reimbursement a reversal (clawback) undoes,
    # so clawbacks net against the right kind of loss (lost inbound / lost in warehouse / damaged in warehouse).
    """
    ALTER TABLE inbound_reimb ADD COLUMN IF NOT EXISTS orig_id text;
    ALTER TABLE inbound_reimb ADD COLUMN IF NOT EXISTS orig_type text;
    """,
    # 68: store_pages (Nov 19, 2026): Sephora product-page details read in Nick's Chrome (description incl. set contents,
    # highlights, ingredients excerpt, out-of-stock SKUs), for the shade / set checkers
    """
    CREATE TABLE IF NOT EXISTS store_pages (
      store       text NOT NULL DEFAULT 'Sephora',
      product_id  text NOT NULL,
      data        jsonb NOT NULL,
      read_at     timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (store, product_id)
    );
    """,
    # 69 (Nick, Nov 20 2026): brands lose the Airtable "can source" flag. Which brands he can sell comes only from
    # Amazon's restriction check (sephora_catalog.sellable, refreshed monthly; Hub doc sephora_jobs/brand_restrictions).
    """
    ALTER TABLE brands DROP COLUMN IF EXISTS can_source;
    """,
    # 70 (Nick, Nov 24 2026): ASINs that never belong in the Lead DB (e.g. Amazon brand "Generic": he can't sell them).
    # Pairs for these ASINs are refused by the catalog upsert, so no job can add them back.
    """
    CREATE TABLE IF NOT EXISTS sephora_blocked_asins (
      asin      text PRIMARY KEY,
      reason    text NOT NULL,
      added_by  text,
      added_at  timestamptz NOT NULL DEFAULT now()
    );
    """,
    # 71 (Nick, Nov 24 2026): Sephora item images (swatch + product shot) read in Nick's old-MacBook Chrome, so the match
    # check and the Match decisions page can compare shades without loading sephora.com from the cloud.
    """
    CREATE TABLE IF NOT EXISTS store_sku_images (
      store         text NOT NULL DEFAULT 'Sephora',
      sku_id        text NOT NULL,
      kind          text NOT NULL,              -- sw (swatch) | main (product shot)
      content_type  text NOT NULL,
      bytes         bytea NOT NULL,
      read_at       timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY (store, sku_id, kind)
    );
    """,
    # 72 (Nick, Nov 24 2026): "if i can't sell them they shouldn't be added to the db". Pairs whose Amazon listing is
    # restricted for Nick leave sephora_catalog and are parked here whole (Nick's marks included), so the monthly
    # restriction check can still test them and put a pair back when the listing opens up.
    """
    CREATE TABLE IF NOT EXISTS sephora_parked_pairs (
      asin        text NOT NULL,
      product_id  text NOT NULL,
      pair        jsonb NOT NULL,
      reason      text NOT NULL,
      parked_at   timestamptz NOT NULL DEFAULT now(),
      checked_at  timestamptz,
      PRIMARY KEY (asin, product_id)
    );
    """,
    # FBA stock and inbound per seller SKU (Nick, Nov 29, 2026). fba_stock = the latest read of every SKU, overwritten
    # by the daily job; fba_stock_daily = one row per SKU per day, kept, for trends and what a suggestion saw.
    """
    CREATE TABLE IF NOT EXISTS fba_stock (
      sku                text PRIMARY KEY,
      asin               text NOT NULL,
      fnsku              text,
      fulfillable        integer NOT NULL DEFAULT 0,
      reserved           integer NOT NULL DEFAULT 0,
      inbound_working    integer NOT NULL DEFAULT 0,
      inbound_shipped    integer NOT NULL DEFAULT 0,
      inbound_receiving  integer NOT NULL DEFAULT 0,
      read_at            timestamptz NOT NULL
    );
    """,
    "CREATE INDEX IF NOT EXISTS fba_stock_asin ON fba_stock (asin)",
    """
    CREATE TABLE IF NOT EXISTS fba_stock_daily (
      day          date NOT NULL,
      sku          text NOT NULL,
      asin         text NOT NULL,
      fulfillable  integer NOT NULL,
      reserved     integer NOT NULL,
      inbound      integer NOT NULL,
      PRIMARY KEY (day, sku)
    );
    """,
    "CREATE INDEX IF NOT EXISTS fba_stock_daily_asin ON fba_stock_daily (asin, day)",
    # Unused since Dec 7, 2026 (its feature was undone: Seller Central is read daily instead). Migrations are numbered by
    # position, so this entry must stay.
    """
    CREATE TABLE IF NOT EXISTS inbound_receipts (
      shipment_id text NOT NULL,
      sku         text NOT NULL,
      day         date NOT NULL,
      units       integer NOT NULL,
      PRIMARY KEY (shipment_id, sku, day)
    );
    """,
    # Slow-seller rule (Nick, Dec 8, 2026): an open suggestion with slow_reason shows on the Slow sellers tab, not To review.
    "ALTER TABLE sephora_candidates ADD COLUMN IF NOT EXISTS slow_reason text",
    # QVC in the Lead DB (Nick, Dec 9, 2026): suggestions are keyed by store too, so one ASIN can be a Sephora and a QVC
    # suggestion on the same day. Drops the old UNIQUE (asin, found_on) whatever its name.
    """
    DO $$ DECLARE c text; BEGIN
      SELECT conname INTO c FROM pg_constraint WHERE conrelid = 'sephora_candidates'::regclass AND contype = 'u'
         AND pg_get_constraintdef(oid) = 'UNIQUE (asin, found_on)';
      IF c IS NOT NULL THEN EXECUTE 'ALTER TABLE sephora_candidates DROP CONSTRAINT ' || quote_ident(c); END IF;
    END $$;
    CREATE UNIQUE INDEX IF NOT EXISTS sephora_candidates_store_asin_day ON sephora_candidates (store, asin, found_on);
    """,
]


async def migrate() -> None:
    assert pool is not None
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_version (version integer NOT NULL)"
            )
            # One app instance migrates at a time.
            await conn.execute("SELECT pg_advisory_xact_lock(724113)")
            cur = await conn.execute("SELECT max(version) AS v FROM schema_version")
            row = await cur.fetchone()
            current = (row or {}).get("v") or 0
            for i, sql in enumerate(MIGRATIONS, start=1):
                if i <= current:
                    continue
                await conn.execute(sql)
                await conn.execute("INSERT INTO schema_version (version) VALUES (%s)", (i,))
