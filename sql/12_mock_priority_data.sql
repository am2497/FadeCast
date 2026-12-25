-- Fadecast database: step 12 (mock data for the priority system)
-- Supervisory meeting 4 (7 Dec 2026): test the priority system on a known (mock) dataset first,
-- with random names, ages and needs. The names, ages and needs below are MADE UP (generated with
-- AI help, declared in the report). The share of people with each need is a rough assumption for
-- testing, not a real statistic.
--
-- Step 1 rebuilds the replay history up to yesterday (same method as step 10).
-- Step 2 gives every test walk-in a random first name, an age, and (for about 1 in 4) a need.
-- All rows stay marked is_test = true. Remove them with:  delete from public.bookings where is_test;

delete from public.bookings where is_test;  -- their wait_estimates go too (on delete cascade)

with settings as (
  -- space test appointments by the longest service, so they never overlap
  select max(duration_minutes) as gap,
         min(id) as first_service, max(id) as second_service
  from public.services where active
),
days as (
  select d::date as day, (extract(isodow from d) - 1)::int as dow, (current_date - d::date) as days_ago
  from generate_series(current_date - 140, current_date - 1, interval '1 day') d
),
plan as (
  -- customers per barber per day (Mon, Tue, Wed, Thu, Fri, Sat, Sun), growing by about 2 over 20 weeks
  select dy.day, dy.dow, h.opens, b.id as barber_id, st.gap, st.first_service, st.second_service,
         (extract(epoch from h.closes - h.opens) / 60 / st.gap)::int as capacity,
         greatest(1, round((array[4, 3, 0, 0, 8, 9, 7])[dy.dow + 1]
                           + (140 - dy.days_ago) / 70.0
                           + random() * 2.4 - 1.2)::int) as wanted
  from days dy
  join public.opening_hours h on h.day_of_week = dy.dow and not h.closed
  cross join public.barbers b
  cross join settings st
  where b.active
),
slots as (
  -- pick which hours are used; later slots are favoured, strongly from Friday to Sunday
  select p.day, p.opens, p.barber_id, p.gap, x.k, random() as r_type, random() as r_show, random() as r_late,
         case when random() < 0.6 then p.first_service else p.second_service end as service_id
  from plan p
  cross join lateral (
    select k from generate_series(0, p.capacity - 1) k
    order by random() - k * (case when p.dow in (4, 5, 6) then 0.12 else 0.06 end)
    limit least(p.wanted, p.capacity)
  ) x
),
booking_rows as (
  select s.*, sv.duration_minutes,
         ((s.day + s.opens + make_interval(mins => s.k * s.gap)) at time zone 'Europe/London') as start_at,
         case when s.r_type >= 0.4 and s.r_show < 0.08 then 'no_show' else 'finished' end as final_status
  from slots s join public.services sv on sv.id = s.service_id
)
insert into public.bookings (walk_in_name, is_walk_in, barber_id, service_id, start_time, end_time, status,
                             created_at, started_at, finished_at, is_test)
select case when r.r_type < 0.4 then 'Test walk-in' end,
       r.r_type < 0.4,
       r.barber_id,
       r.service_id,
       r.start_at,
       r.start_at,  -- the finish time is filled in by the booking trigger
       r.final_status,
       r.start_at - interval '2 days',
       case when r.final_status = 'finished' then r.start_at + make_interval(mins => (r.r_late * 8)::int) end,
       case when r.final_status = 'finished'
            then r.start_at + make_interval(mins => (r.r_late * 8)::int + r.duration_minutes) end,
       true
from booking_rows r;

-- Test wait estimates for walk-ins: what was shown, and how long they really waited (random, not from the estimator)
insert into public.wait_estimates (booking_id, estimated_minutes, estimated_at, actual_start)
select b.id, e.est, b.started_at - make_interval(mins => greatest(0, e.est + e.noise)), b.started_at
from public.bookings b
cross join lateral (
  select (5 + floor(random() * 35))::int as est, (floor(random() * 17) - 8)::int as noise, b.id as same_row
) e
where b.is_test and b.is_walk_in and b.status = 'finished';

-- A walk-in "arrives" when their wait estimate was given
update public.bookings b set created_at = w.estimated_at
from public.wait_estimates w
where w.booking_id = b.id and b.is_test;

-- Step 2: names, ages and needs on the test walk-ins
with names as (
  select array['Aaron','Adam','Ali','Amir','Ben','Bilal','Callum','Charlie','Daniel','Dev','Ethan','Faisal',
               'George','Hamza','Harry','Ibrahim','Isaac','Jack','Jamal','James','Jordan','Kai','Kofi','Leo',
               'Liam','Luca','Marcus','Mason','Mohammed','Nathan','Noah','Oliver','Omar','Oscar','Ravi','Reece',
               'Ryan','Sam','Theo','Tom','Tyler','Usman','Will','Yusuf','Zak'] as list
),
picked as (
  select b.id, random() as r_age, random() as r_need, random() as r_kind, random() as r_name
  from public.bookings b where b.is_test and b.is_walk_in
)
update public.bookings b
set walk_in_name = n.list[1 + floor(p.r_name * array_length(n.list, 1))::int],
    age_years = case when p.r_age < 0.06 then 6 + floor(random() * 6)::int     -- child under 12
                     when p.r_age < 0.88 then 16 + floor(random() * 49)::int   -- 16 to 64
                     when p.r_age < 0.96 then 65 + floor(random() * 10)::int   -- 65 to 74
                     else 75 + floor(random() * 15)::int end,                  -- 75 and over
    needs = case when p.r_need >= 0.25 then '{}'::text[]
                 else array[(array['mobility','pain_fatigue','neurodivergent','anxiety','sight',
                                   'hearing','carer'])[1 + floor(p.r_kind * 7)::int]] end
from picked p, names n
where b.id = p.id;

select count(*) as test_bookings,
       count(*) filter (where is_walk_in) as walk_ins,
       count(*) filter (where is_walk_in and cardinality(needs) > 0) as walk_ins_with_needs,
       count(*) filter (where is_walk_in and age_years >= 65) as walk_ins_65_plus,
       count(*) filter (where status = 'no_show') as no_shows,
       min(start_time)::date as first_day, max(start_time)::date as last_day
from public.bookings where is_test;
