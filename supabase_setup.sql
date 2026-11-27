-- =============================================================================
--  supabase_setup.sql
--  Run this ONCE in your Supabase project:  Dashboard -> SQL Editor -> New query
--  -> paste everything -> Run.
--
--  It creates the sightings table and the photo bucket ("drone-photos") the
--  Drone App uses, and it ends with a check table: every line should say "ok".
--
--  Order matters: the pieces that always work come first, so if your project
--  refuses one of them you are never left half set up.
--
--  Safe to run again at any time: everything is idempotent.
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 1) The table with one row per photo
-- ---------------------------------------------------------------------------
create table if not exists public.sightings (
    id            bigint generated always as identity primary key,
    species_name  text        not null,
    description   text,
    category      text        default 'none',
    photo_url     text,
    photo_file    text,
    latitude      double precision not null,
    longitude     double precision not null,
    altitude_m    double precision,
    waypoint_name text,
    captured_at   timestamptz not null default now()
);

-- Handy indexes for browsing your findings later.
create index if not exists sightings_captured_at_idx on public.sightings (captured_at desc);
create index if not exists sightings_species_idx     on public.sightings (species_name);

-- ---------------------------------------------------------------------------
-- 2) Table permissions.
--    Row Level Security (section 3) decides *which rows* a key may touch;
--    GRANT decides whether the key may touch the table at all. Projects differ
--    in which of the two they set up by default, so we ask for both. Without
--    this you get:  permission denied for table sightings (code 42501)
-- ---------------------------------------------------------------------------
grant usage on schema public to anon, authenticated;
grant select, insert on public.sightings to anon, authenticated;

-- ---------------------------------------------------------------------------
-- 3) Row Level Security.
--
--  ⚠️  This is a DEMO policy: it lets anyone holding the publishable key insert
--      rows and read them. That is what a beginner project needs to get going.
--      Before you use this for anything real, replace it with a policy that
--      only allows your own signed-in users (auth.uid()), and keep the
--      service_role key strictly on a server.
-- ---------------------------------------------------------------------------
alter table public.sightings enable row level security;

drop policy if exists "drone app can insert sightings" on public.sightings;
create policy "drone app can insert sightings"
    on public.sightings for insert
    to anon, authenticated
    with check (true);

drop policy if exists "drone app can read sightings" on public.sightings;
create policy "drone app can read sightings"
    on public.sightings for select
    to anon, authenticated
    using (true);

-- ---------------------------------------------------------------------------
-- 4) The storage bucket that holds the photos.
--    (public = true so the photo_url saved in the database can be opened by
--     anyone, which is what you want for a demo project)
--
--    If this single statement is the one your project rejects, just make the
--    bucket by hand instead - Storage -> New bucket -> name it exactly
--    "drone-photos" -> tick "Public". The check at the end will tell you.
-- ---------------------------------------------------------------------------
insert into storage.buckets (id, name, public)
values ('drone-photos', 'drone-photos', true)
on conflict (id) do update set public = true;

-- ---------------------------------------------------------------------------
-- 5) Storage policies for that bucket: upload + read photos
-- ---------------------------------------------------------------------------
drop policy if exists "drone app can upload photos" on storage.objects;
create policy "drone app can upload photos"
    on storage.objects for insert
    to anon, authenticated
    with check (bucket_id = 'drone-photos');

drop policy if exists "anyone can view drone photos" on storage.objects;
create policy "anyone can view drone photos"
    on storage.objects for select
    to anon, authenticated
    using (bucket_id = 'drone-photos');

-- ---------------------------------------------------------------------------
-- 6) THE CHECK - read the table this query prints.
--    Every row should say "ok". Anything that says MISSING names the section
--    above that did not take effect (the editor shows a failed statement in
--    red - send me that message and I can tell you the exact fix).
-- ---------------------------------------------------------------------------
select 'sightings table' as check_name,
       case
           when to_regclass('public.sightings') is not null then 'ok'
           else 'MISSING - section 1 did not run'
       end as result
union all
select 'anon can insert + read sightings',
       case
           when has_table_privilege('anon', 'public.sightings', 'INSERT')
                and has_table_privilege('anon', 'public.sightings', 'SELECT')
           then 'ok'
           else 'MISSING - section 2 did not run'
       end
union all
select 'policies on sightings',
       case
           when (select count(*) from pg_policies
                 where schemaname = 'public' and tablename = 'sightings'
                   and cmd in ('INSERT', 'SELECT', 'ALL')) >= 2
           then 'ok'
           else 'MISSING - section 3 did not run'
       end
union all
select 'bucket drone-photos (public)',
       case
           when exists (select 1 from storage.buckets where id = 'drone-photos' and public)
           then 'ok'
           else 'MISSING - section 4 did not run: make the bucket by hand in Storage -> New bucket'
       end
union all
select 'policies on the bucket',
       case
           when (select count(*) from pg_policies
                 where schemaname = 'storage' and tablename = 'objects'
                   and policyname in ('drone app can upload photos', 'anyone can view drone photos')) = 2
           then 'ok'
           else 'MISSING - section 5 did not run'
       end;
