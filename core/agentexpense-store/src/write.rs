//! The persistence boundary for pure write plans.

#[derive(Debug)]
pub enum ApplyError<E> {
    Stale,
    Backend(E),
}
