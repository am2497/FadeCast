-- Fadecast database: step 13 (QR check-in and the shop screen)
-- A QR code on the counter (and on the shop screen) opens the Check in page. A customer with a booking
-- today, or who joined the queue from their phone, taps "I'm here". Staff then see who has arrived.
-- This gives the real-time arrival signal without a camera, so no biometric data is collected.

alter table public.bookings add column if not exists checked_in_at timestamptz;

-- A customer checks in for their own booking today, or their own place in the queue
create or replace function public.check_in(p_id bigint)
returns timestamptz
language plpgsql
security definer set search_path = ''
as $$
declare
  t timestamptz;
begin
  if auth.uid() is null then
    raise exception 'Please sign in first.';
  end if;
  update public.bookings
  set checked_in_at = coalesce(checked_in_at, now())
  where id = p_id
    and customer_id = auth.uid()
    and status in ('booked', 'waiting')
    and (start_time at time zone 'Europe/London')::date = (now() at time zone 'Europe/London')::date
  returning checked_in_at into t;
  if t is null then
    raise exception 'There is no booking to check in for today.';
  end if;
  return t;
end;
$$;
revoke execute on function public.check_in(bigint) from public, anon;
grant execute on function public.check_in(bigint) to authenticated;

-- Walk-ins added by staff are standing in the shop, so they count as checked in straight away
create or replace function public.walk_in_is_here()
returns trigger
language plpgsql
as $$
begin
  if new.is_walk_in and new.customer_id is null and new.checked_in_at is null then
    new.checked_in_at := now();
  end if;
  return new;
end;
$$;
drop trigger if exists walk_in_is_here on public.bookings;
create trigger walk_in_is_here before insert on public.bookings
  for each row execute function public.walk_in_is_here();
