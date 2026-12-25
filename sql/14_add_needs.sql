-- Fadecast database: step 14 (the owner can add a new need)
-- Supervisory meeting 4 (7 Dec 2026): the system must be scalable, so if a new kind of need comes up
-- the shop can "tell the system". The owner adds it in Settings > Priority queue with its points.
-- A need can also be switched off; switched-off needs are hidden and score 0.

alter table public.priority_factors add column if not exists active boolean not null default true;

drop policy if exists "Owner can add needs" on public.priority_factors;
create policy "Owner can add needs" on public.priority_factors
  for insert to authenticated with check (public.my_role() = 'owner' and not automatic);

create or replace function public.needs_score(p_needs text[], p_age integer)
returns integer
language sql
stable
security definer set search_path = ''
as $$
  select least(100, coalesce(sum(f.weight), 0))::int
  from public.priority_factors f
  where f.active and (
        (not f.automatic and f.code = any (coalesce(p_needs, '{}')))
     or (f.automatic and (
           (f.code = 'age_75' and p_age >= 75)
        or (f.code = 'age_65' and p_age between 65 and 74)
        or (f.code = 'child'  and (p_age < 12 or 'child' = any (coalesce(p_needs, '{}')))))));
$$;
