-- Fadecast 15: learned haircut times, the fairness report, the "go live" switch,
-- no-shows only after the start time, and the barbers' weight check (25 Dec 2026).

-- 1. "Go live" switch: the owner can hide the made-up test data from the dashboard and forecast
alter table public.priority_settings add column if not exists include_test_data boolean not null default true;

create or replace function public.use_test_data()
returns boolean
language sql
stable
security definer set search_path = ''
as $$
  select coalesce((select include_test_data from public.priority_settings where id = 1), true);
$$;

create or replace function public.daily_stats(p_days integer)
returns table (day date, served integer, no_shows integer, walk_ins integer, online integer)
language sql
stable
security definer set search_path = ''
as $$
  select (b.start_time at time zone 'Europe/London')::date,
         (count(*) filter (where b.status = 'finished'))::int,
         (count(*) filter (where b.status = 'no_show'))::int,
         (count(*) filter (where b.status = 'finished' and b.is_walk_in))::int,
         (count(*) filter (where b.status = 'finished' and not b.is_walk_in))::int
  from public.bookings b
  where public.my_role() = 'owner'
    and (public.use_test_data() or not b.is_test)
    and b.start_time >= now() - make_interval(days => p_days)
    and b.start_time < now()
  group by 1
  order by 1;
$$;

create or replace function public.hourly_stats(p_days integer)
returns table (day_of_week integer, hour integer, served integer)
language sql
stable
security definer set search_path = ''
as $$
  select (extract(isodow from b.start_time at time zone 'Europe/London') - 1)::int,
         extract(hour from b.start_time at time zone 'Europe/London')::int,
         count(*)::int
  from public.bookings b
  where public.my_role() = 'owner'
    and (public.use_test_data() or not b.is_test)
    and b.status = 'finished'
    and b.start_time >= now() - make_interval(days => p_days)
  group by 1, 2;
$$;

create or replace function public.wait_accuracy(p_days integer)
returns table (estimated_at timestamptz, estimated_minutes integer, actual_minutes numeric)
language sql
stable
security definer set search_path = ''
as $$
  select w.estimated_at, w.estimated_minutes,
         round((extract(epoch from w.actual_start - w.estimated_at) / 60.0)::numeric, 1)
  from public.wait_estimates w
  join public.bookings b on b.id = w.booking_id
  where public.my_role() = 'owner'
    and (public.use_test_data() or not b.is_test)
    and w.actual_start is not null
    and w.estimated_at >= now() - make_interval(days => p_days)
  order by w.estimated_at;
$$;

-- 2. Learned haircut times (RQ2): how long each barber really takes, compared with the planned length.
--    1.10 means 10% longer than planned. Counts only, no names, so the public queue can use it.
create or replace function public.barber_pace(p_days integer default 60)
returns table (barber_id bigint, pace numeric, haircuts integer)
language sql
stable
security definer set search_path = ''
as $$
  select b.barber_id,
         round((percentile_cont(0.5) within group (
                  order by extract(epoch from b.finished_at - b.started_at) / 60.0 / s.duration_minutes))::numeric, 2),
         count(*)::int
  from public.bookings b
  join public.services s on s.id = b.service_id
  where b.status = 'finished'
    and b.started_at is not null and b.finished_at > b.started_at
    and (public.use_test_data() or not b.is_test)
    and b.finished_at >= now() - make_interval(days => p_days)
    -- leave out the obvious mistakes, such as a customer started and finished by accident
    and extract(epoch from b.finished_at - b.started_at) / 60.0 between 5 and 180
  group by b.barber_id;
$$;

-- 3. Fairness report (RQ5): real waits of walk-ins, grouped by needs. Owner only.
create or replace function public.priority_fairness(p_days integer)
returns table (needs_group text, walk_ins integer, average_wait numeric, median_wait numeric, longest_wait numeric)
language sql
stable
security definer set search_path = ''
as $$
  with waits as (
    select case when public.needs_score(b.needs, b.age_years) >= 20 then 'Needs score 20+'
                when public.needs_score(b.needs, b.age_years) > 0 then 'Needs score 1-19'
                else 'No needs' end as grp,
           extract(epoch from w.actual_start - w.estimated_at) / 60.0 as wait
    from public.wait_estimates w
    join public.bookings b on b.id = w.booking_id
    where public.my_role() = 'owner'
      and (public.use_test_data() or not b.is_test)
      and w.actual_start is not null
      and w.estimated_at >= now() - make_interval(days => p_days)
  )
  select grp, count(*)::int, round(avg(wait)::numeric, 1),
         round((percentile_cont(0.5) within group (order by wait))::numeric, 1), round(max(wait)::numeric, 1)
  from waits group by grp order by grp;
$$;

-- 4. A booked customer can only be marked a no-show once their booking time has started (found in T25)
create or replace function public.set_status(p_id bigint, p_status text, p_barber bigint default null)
returns void
language plpgsql
security definer set search_path = ''
as $$
declare
  n integer;
begin
  if coalesce(public.my_role(), '') not in ('barber', 'owner') then
    raise exception 'Only staff can do this.';
  end if;
  if p_status = 'in_chair' then
    update public.bookings
    set status = 'in_chair',
        started_at = now(),
        barber_id = coalesce(p_barber, barber_id),
        start_time = case when is_walk_in then now() else start_time end
    where id = p_id and status in ('booked', 'waiting');
    get diagnostics n = row_count;
    update public.wait_estimates set actual_start = now() where booking_id = p_id and actual_start is null;
  elsif p_status = 'finished' then
    update public.bookings set status = 'finished', finished_at = now()
    where id = p_id and status = 'in_chair';
    get diagnostics n = row_count;
  elsif p_status = 'no_show' then
    if exists (select 1 from public.bookings
               where id = p_id and status = 'booked' and not is_walk_in and start_time > now()) then
      raise exception 'This booking has not started yet, so it cannot be marked a no-show.';
    end if;
    update public.bookings set status = 'no_show'
    where id = p_id and status in ('booked', 'waiting');
    get diagnostics n = row_count;
  else
    raise exception 'Unknown status.';
  end if;
  if n = 0 then
    raise exception 'That booking has already changed. Refresh the page.';
  end if;
end;
$$;

-- 5. The barbers' weight check: they choose who should go first in pairs of made-up customers
create table if not exists public.weight_checks (
  id bigint generated always as identity primary key,
  profile_id uuid references public.profiles (id) on delete set null,
  person_a jsonb not null,
  person_b jsonb not null,
  choice text not null check (choice in ('a', 'b', 'same')),
  system_choice text not null check (system_choice in ('a', 'b', 'same')),
  created_at timestamptz not null default now()
);
alter table public.weight_checks enable row level security;
drop policy if exists "Staff add their own weight checks" on public.weight_checks;
create policy "Staff add their own weight checks" on public.weight_checks
  for insert to authenticated with check (public.my_role() in ('barber', 'owner') and profile_id = auth.uid());
drop policy if exists "Staff read weight checks" on public.weight_checks;
create policy "Staff read weight checks" on public.weight_checks
  for select to authenticated using (public.my_role() in ('barber', 'owner'));
drop policy if exists "Owner deletes weight checks" on public.weight_checks;
create policy "Owner deletes weight checks" on public.weight_checks
  for delete to authenticated using (public.my_role() = 'owner');

revoke execute on function public.use_test_data() from public;
grant execute on function public.use_test_data() to anon, authenticated;
revoke execute on function public.barber_pace(integer) from public;
grant execute on function public.barber_pace(integer) to anon, authenticated;
revoke execute on function public.priority_fairness(integer) from public, anon;
grant execute on function public.priority_fairness(integer) to authenticated;
