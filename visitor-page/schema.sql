-- daily totals; no address, no user agent text, no free text
create table if not exists visits(
  day text, source text, format text, class text, signed int, first int, n int,
  primary key(day, source, format, class, signed, first));
create table if not exists hellos(day text, source text, who text, why text, n int, primary key(day, source, who, why));
-- keyed hashes of today's visitors, only to tell a first visit from a repeat; older days are deleted at the next visit
create table if not exists seen(day text, h text, primary key(day, h));
