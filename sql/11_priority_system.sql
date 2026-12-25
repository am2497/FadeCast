-- Fadecast database: step 11 (the priority system for the walk-in queue)
-- Added after supervisory meeting 4 (7 Dec 2026), where my supervisor made a weighted
-- priority queue the core of the project.
--
-- How it works, in short:
--   * Customers answer a short "About you" form: date of birth and any access needs (optional).
--   * Each need has a weight (points). A walk-in's needs score is the sum of their weights, up to 100.
--   * The score turns into a "head start" of up to 20 minutes in the walk-in queue
--     (score 100 = treated as if they arrived 20 minutes earlier). Waiting time still counts,
--     so nobody can be overtaken by more than 20 minutes and nobody waits forever.
--   * Booked appointments are never moved. Only the order of walk-ins changes.
--   * Customers never see a score. Staff see the score and the needs, so they can help.
--   * The owner can change the weights, the maximum head start, or switch the system off.

-- 1. The factors and their weights (the owner can change the weights in Shop settings)
create table if not exists public.priority_factors (
  code text primary key,
  label text not null,          -- what the customer sees in the form
  staff_label text not null,    -- the short version staff see
  weight integer not null check (weight between 0 and 100),
  automatic boolean not null default false,  -- age bands are worked out from the date of birth
  sort integer not null default 0
);

insert into public.priority_factors (code, label, staff_label, weight, automatic, sort) values
  ('age_75',        'Aged 75 or over',                                                    'Aged 75+',          15, true,  1),
  ('age_65',        'Aged 65 to 74',                                                      'Aged 65–74',         8, true,  2),
  ('child',         'A child under 12',                                                   'Child under 12',     8, true,  3),
  ('mobility',      'Difficulty standing or walking, or I use a wheelchair',              'Mobility',          20, false, 4),
  ('pain_fatigue',  'A long-term condition, pain or tiredness that makes waiting hard',   'Pain / fatigue',    15, false, 5),
  ('neurodivergent','Autism, ADHD, or I find noise and busy places overwhelming',         'Sensory / autism',  15, false, 6),
  ('anxiety',       'Anxiety or panic in crowded places',                                 'Anxiety',           10, false, 7),
  ('pregnancy',     'Pregnant',                                                           'Pregnant',          10, false, 8),
  ('sight',         'Sight loss',                                                         'Sight loss',         5, false, 9),
  ('hearing',       'Hearing loss (we will come and get you rather than call your name)', 'Hearing loss',       5, false, 10),
  ('carer',         'I am looking after a child or another person while I wait',          'Carer with them',    5, false, 11)
on conflict (code) do nothing;

alter table public.priority_factors enable row level security;
drop policy if exists "Anyone logged in can read the factors" on public.priority_factors;
create policy "Anyone logged in can read the factors" on public.priority_factors
  for select to authenticated using (true);
drop policy if exists "Owner can change the weights" on public.priority_factors;
create policy "Owner can change the weights" on public.priority_factors
  for update to authenticated using (public.my_role() = 'owner') with check (public.my_role() = 'owner');

-- 2. Shop-wide priority settings (one row)
create table if not exists public.priority_settings (
  id integer primary key default 1 check (id = 1),
  enabled boolean not null default true,
  max_head_start_minutes integer not null default 20 check (max_head_start_minutes between 0 and 60),
  match_slack_minutes integer not null default 15 check (match_slack_minutes between 0 and 60)
);
insert into public.priority_settings (id) values (1) on conflict (id) do nothing;

alter table public.priority_settings enable row level security;
drop policy if exists "Anyone logged in can read the settings" on public.priority_settings;
create policy "Anyone logged in can read the settings" on public.priority_settings
  for select to anon, authenticated using (true);
drop policy if exists "Owner can change the settings" on public.priority_settings;
create policy "Owner can change the settings" on public.priority_settings
  for update to authenticated using (public.my_role() = 'owner') with check (public.my_role() = 'owner');

-- 3. Each customer's answers to the "About you" form. Deleted with their account (on delete cascade).
create table if not exists public.customer_needs (
  profile_id uuid primary key references public.profiles (id) on delete cascade,
  date_of_birth date check (date_of_birth > date '1900-01-01'),
  needs text[] not null default '{}',
  consent boolean not null default false,   -- they agreed their needs can be used and seen by staff
  answered_at timestamptz not null default now()
);

alter table public.customer_needs enable row level security;
drop policy if exists "Customers manage their own answers" on public.customer_needs;
create policy "Customers manage their own answers" on public.customer_needs
  for all to authenticated using (profile_id = auth.uid()) with check (profile_id = auth.uid());
drop policy if exists "Staff can read answers" on public.customer_needs;
create policy "Staff can read answers" on public.customer_needs
  for select to authenticated using (public.my_role() in ('barber', 'owner'));

-- 4. A walk-in carries a copy of their needs and age, taken when they join the queue
alter table public.bookings
  add column if not exists needs text[] not null default '{}',
  add column if not exists age_years integer check (age_years between 0 and 120);

-- 5. What each barber is confident with (the same codes as the factors)
alter table public.barbers add column if not exists specialisms text[] not null default '{}';

-- 6. The needs score: the sum of the weights that apply, capped at 100
create or replace function public.needs_score(p_needs text[], p_age integer)
returns integer
language sql
stable
security definer set search_path = ''
as $$
  select least(100, coalesce(sum(f.weight), 0))::int
  from public.priority_factors f
  where (not f.automatic and f.code = any (coalesce(p_needs, '{}')))
     or (f.automatic and (
           (f.code = 'age_75' and p_age >= 75)
        or (f.code = 'age_65' and p_age between 65 and 74)
        or (f.code = 'child'  and (p_age < 12 or 'child' = any (coalesce(p_needs, '{}'))))));
$$;

-- Age in whole years today
create or replace function public.age_on(p_dob date, p_day date default current_date)
returns integer
language sql
immutable
as $$
  select case when p_dob is null then null else extract(year from age(p_day, p_dob))::int end;
$$;

-- 7. Today's queue, now with each walk-in's needs score. The score is an anonymous number;
--    the needs themselves are only sent to staff, because they are health information.
drop function if exists public.queue_snapshot();
create function public.queue_snapshot()
returns table (id bigint, is_walk_in boolean, barber_id bigint, status text, start_time timestamptz,
               end_time timestamptz, started_at timestamptz, created_at timestamptz,
               duration_minutes integer, mine boolean, priority_score integer, needs text[], age_years integer)
language sql
stable
security definer set search_path = ''
as $$
  select b.id, b.is_walk_in, b.barber_id, b.status, b.start_time, b.end_time, b.started_at, b.created_at,
         s.duration_minutes, coalesce(b.customer_id = auth.uid(), false),
         case when (select enabled from public.priority_settings where id = 1)
              then public.needs_score(b.needs, b.age_years) else 0 end,
         case when public.my_role() in ('barber', 'owner') then b.needs end,
         case when public.my_role() in ('barber', 'owner') then b.age_years end
  from public.bookings b
  join public.services s on s.id = b.service_id
  where b.start_time >= ((now() at time zone 'Europe/London')::date::timestamp at time zone 'Europe/London')
    and b.start_time < (((now() at time zone 'Europe/London')::date + 1)::timestamp at time zone 'Europe/London')
    and (b.status in ('waiting', 'in_chair')
         or (b.status = 'booked' and b.start_time >= now() - interval '30 minutes'))
  order by b.created_at;
$$;
grant execute on function public.queue_snapshot() to anon, authenticated;

-- 8. Joining from the website copies the customer's needs and age onto the queue entry,
--    but only if they agreed to it
create or replace function public.join_queue(p_service bigint, p_barber bigint, p_estimate integer)
returns bigint
language plpgsql
security definer set search_path = ''
as $$
declare
  new_id bigint;
  who text;
  my_needs text[] := '{}';
  my_age integer;
begin
  if auth.uid() is null then
    raise exception 'Please log in first.';
  end if;
  if exists (select 1 from public.bookings where customer_id = auth.uid() and status = 'waiting') then
    raise exception 'You are already in the queue.';
  end if;
  select full_name into who from public.profiles where id = auth.uid();
  select case when n.consent then n.needs else '{}' end, public.age_on(n.date_of_birth)
    into my_needs, my_age
  from public.customer_needs n where n.profile_id = auth.uid();
  insert into public.bookings (customer_id, walk_in_name, is_walk_in, barber_id, service_id, start_time, status,
                               needs, age_years)
  values (auth.uid(), coalesce(who, 'Customer'), true, p_barber, p_service, now(), 'waiting',
          coalesce(my_needs, '{}'), my_age)
  returning id into new_id;
  insert into public.wait_estimates (booking_id, estimated_minutes) values (new_id, p_estimate);
  return new_id;
end;
$$;

-- 9. Staff adding a walk-in can tick any needs the customer mentions (with their agreement)
drop function if exists public.add_walk_in(text, bigint, bigint, integer);
create or replace function public.add_walk_in(p_name text, p_service bigint, p_barber bigint, p_estimate integer,
                                              p_needs text[] default '{}', p_age integer default null)
returns bigint
language plpgsql
security definer set search_path = ''
as $$
declare
  new_id bigint;
begin
  if coalesce(public.my_role(), '') not in ('barber', 'owner') then
    raise exception 'Only staff can add walk-ins.';
  end if;
  insert into public.bookings (walk_in_name, is_walk_in, barber_id, service_id, start_time, status, needs, age_years)
  values (coalesce(nullif(trim(p_name), ''), 'Walk-in'), true, p_barber, p_service, now(), 'waiting',
          coalesce(p_needs, '{}'), p_age)
  returning id into new_id;
  insert into public.wait_estimates (booking_id, estimated_minutes) values (new_id, p_estimate);
  return new_id;
end;
$$;
revoke execute on function public.add_walk_in(text, bigint, bigint, integer, text[], integer) from public, anon;
grant execute on function public.add_walk_in(text, bigint, bigint, integer, text[], integer) to authenticated;

-- 10. Erasing a customer also removes their needs from past visits (the answers row is deleted with the profile)
create or replace function public.erase_customer(p_customer uuid)
returns integer
language plpgsql
security definer set search_path = ''
as $$
declare
  kept integer;
begin
  if public.my_role() is distinct from 'owner' then
    raise exception 'Only the owner can do this.';
  end if;
  if not exists (select 1 from public.profiles where id = p_customer and role = 'customer') then
    raise exception 'Only customer accounts can be erased here.';
  end if;
  update public.bookings set status = 'cancelled'
  where customer_id = p_customer and status in ('booked', 'waiting');
  update public.bookings set walk_in_name = case when is_walk_in then 'Erased customer' end,
                             needs = '{}', age_years = null
  where customer_id = p_customer;
  select count(*) into kept from public.bookings where customer_id = p_customer;
  delete from auth.users where id = p_customer;
  return kept;
end;
$$;

-- 11. A demo queue for testing and the IPD video: the owner can fill today's queue with
--     made-up walk-ins (marked as test data) and clear them again
create or replace function public.demo_queue(p_fill boolean)
returns integer
language plpgsql
security definer set search_path = ''
as $$
declare
  n integer;
  svc bigint;
begin
  if public.my_role() is distinct from 'owner' then
    raise exception 'Only the owner can do this.';
  end if;
  delete from public.bookings where is_test and walk_in_name like 'Demo:%' and status in ('waiting', 'in_chair');
  if not p_fill then
    return 0;
  end if;
  select min(id) into svc from public.services where active;
  insert into public.bookings (walk_in_name, is_walk_in, barber_id, service_id, start_time, status,
                               created_at, needs, age_years, is_test)
  select 'Demo: ' || d.name, true, null, svc, now(), 'waiting',
         now() - make_interval(mins => d.waited), d.needs, d.age, true
  from (values
    ('Callum',    32, '{}'::text[],                         30),
    ('Tom',       24, '{}'::text[],                         20),
    ('Mrs Patel', 78, '{}'::text[],                         18),
    ('Dan',       36, '{hearing}'::text[],                  15),
    ('Leon',      41, '{mobility,pain_fatigue}'::text[],    10),
    ('Amir',       9, '{neurodivergent}'::text[],            8),
    ('Kofi',      29, '{}'::text[],                          3)
  ) as d(name, age, needs, waited);
  get diagnostics n = row_count;
  return n;
end;
$$;
revoke execute on function public.demo_queue(boolean) from public, anon;
grant execute on function public.demo_queue(boolean) to authenticated;
