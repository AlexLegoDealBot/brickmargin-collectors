-- ============================================================================
-- BrickMargin · shipping_known
--
-- Records whether eBay stated a deal's shipping charge. When it didn't, the
-- fast lane had been filling the gap with $0 (at $50 and up) or $8 (below),
-- and nothing told the website which charges were real.
--
-- Paste the whole thing into Supabase > SQL Editor and press Run. Safe to run
-- twice. If anything looks wrong it stops and changes nothing. It deletes no
-- rows and removes no columns.
-- ============================================================================
begin;

alter table public.deals add column if not exists shipping_known boolean;
comment on column public.deals.shipping_known is
  'true: eBay stated this shipping charge (free is stated as 0). false: it did not, and shipping holds a working estimate that is never shown.';

-- Rows stored before the column: exactly the two stand-in amounts on a fast-lane row prove nothing.
update public.deals
   set shipping_known = not (source = 'fast'
         and ((item_price >= 50 and shipping = 0) or (item_price < 50 and shipping = 8)))
 where shipping_known is null;

-- Add the column to the end of the live_deals view, whatever that view looks like today.
do $$
declare
  old_def text; opts text; n_before bigint; n_after bigint;
begin
  if exists (select 1 from information_schema.columns
              where table_schema = 'public' and table_name = 'live_deals' and column_name = 'shipping_known') then
    raise notice 'live_deals already has shipping_known';
    return;
  end if;
  select count(*) into n_before from public.live_deals;
  old_def := rtrim(pg_get_viewdef('public.live_deals'::regclass, true), E'; \n');
  select array_to_string(reloptions, ', ') into opts from pg_class where oid = 'public.live_deals'::regclass;
  execute 'create or replace view public.live_deals as select q.*, k.shipping_known from ('
          || old_def || ') q join public.deals k on k.item_id = q.item_id';
  if opts is not null then execute format('alter view public.live_deals set (%s)', opts); end if;
  select count(*) into n_after from public.live_deals;
  if n_after <> n_before then
    raise exception 'live_deals had % rows and would have %: nothing was changed', n_before, n_after;
  end if;
end $$;

commit;
notify pgrst, 'reload schema';

-- What you should see: one row. "stated" and "not stated" add up to "live".
select count(*) as live,
       count(*) filter (where shipping_known) as stated,
       count(*) filter (where not shipping_known) as not_stated
  from public.live_deals;
