-- ============================================================================
-- BrickMargin · price_floor
--
-- A set's value is its latest reading, and a reading can be for loose parts
-- sold under the set's number. This makes the set_values view skip any reading
-- under a quarter of what buyers paid on BrickLink (three or more sealed
-- sales), or of the retail price when there are too few sales. The set then
-- shows its last good reading, or "too few matching listings" when it has none.
--
-- Paste the whole thing into Supabase > SQL Editor and press Run. Safe to run
-- twice. It deletes nothing, keeps a copy of the old view, and stops without
-- changing anything if the result looks wrong.
-- ============================================================================
begin;

create table if not exists public.view_backups (
  id bigint generated always as identity primary key, name text not null, definition text not null, saved_at timestamptz not null default now());
alter table public.view_backups enable row level security;      -- no policies: not readable through the website's key

create temp table before_floor on commit drop as
  select set_num, name, market_value from public.set_values;

do $$
declare
  def text := rtrim(pg_get_viewdef('public.set_values'::regclass, true), E'; \n');
  opts text; hits int; moved int; total int; now_total int;
  spot constant text := 'WHERE \(?comps\.set_num = s\.set_num\)?';
  rule constant text := 'WHERE comps.set_num = s.set_num AND comps.median_sold >= COALESCE(CASE WHEN s.sold_new_qty >= 3 THEN s.sold_new END, s.msrp, 0::numeric) / 4::numeric';
begin
  if def like '%/ 4::numeric%' then raise notice 'the price floor is already in place'; return; end if;
  select count(*) into hits from regexp_matches(def, spot, 'g');
  if hits <> 1 then
    raise exception 'set_values is not built the way this expects (% matches): nothing was changed', hits;
  end if;
  insert into public.view_backups (name, definition) values ('set_values', def);
  select array_to_string(reloptions, ', ') into opts from pg_class where oid = 'public.set_values'::regclass;
  execute 'create or replace view public.set_values as ' || regexp_replace(def, spot, rule);
  if opts is not null then execute format('alter view public.set_values set (%s)', opts); end if;

  select count(*) into total from before_floor;
  select count(*) into now_total from public.set_values;
  select count(*) into moved from before_floor b join public.set_values v using (set_num) where b.market_value is distinct from v.market_value;
  if now_total <> total or moved > 250 then
    raise exception 'unexpected result (% sets, was %; % values would change): nothing was changed', now_total, total, moved;
  end if;
end $$;

create temp table price_floor_report as
  select b.set_num, b.name, b.market_value as value_before, v.market_value as value_after
    from before_floor b join public.set_values v using (set_num)
   where b.market_value is distinct from v.market_value;

commit;
notify pgrst, 'reload schema';

-- What you should see: the sets whose value changed. Around 25 to 100 rows,
-- each going up, or to empty when no good reading is on file.
select * from price_floor_report order by value_before;

-- To undo it, run this on its own:
--   do $$ declare d text; begin
--     select definition into d from public.view_backups where name = 'set_values' order by saved_at limit 1;
--     execute 'create or replace view public.set_values as ' || d;
--   end $$;
