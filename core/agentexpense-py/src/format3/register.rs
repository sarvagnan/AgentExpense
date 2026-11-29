{
    #[path = "binding.rs"]
    mod format3;
    module.add_function(wrap_pyfunction!(format3::format3_identity, module)?)?;
    module.add_class::<format3::SqliteCandidate>()
}
