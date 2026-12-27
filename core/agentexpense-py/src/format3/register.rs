{
    module.add("EvidenceBusy", module.py().get_type::<format3::EvidenceBusy>())?;
    module.add_function(wrap_pyfunction!(format3::format3_identity, module)?)?;
    module.add_function(wrap_pyfunction!(format3::format3_setup_status, module)?)?;
    module.add_function(wrap_pyfunction!(format3::format3_create, module)?)?;
    module.add_function(wrap_pyfunction!(format3::format3_committed_read, module)?)?;
    module.add_function(wrap_pyfunction!(format3::format3_committed_entry, module)?)?;
    module.add_class::<format3::SqliteCandidate>()
}
