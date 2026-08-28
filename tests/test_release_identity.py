from mylar.release_identity import ReleaseIdentity, normalize_issue, normalize_series


def test_normalizes_series_punctuation_and_unicode():
    assert normalize_series("X-Men: The Hellfire Murder") == "x men the hellfire murder"
    assert normalize_series("  Superman—Annual  ") == "superman annual"
    assert normalize_series("Batman & Robin") == normalize_series("Batman and Robin")


def test_normalizes_special_and_decimal_issue_numbers():
    assert normalize_issue("#001.50") == "1.5"
    assert normalize_issue("½") == "0.5"
    assert normalize_issue("0½") == "0.5"
    assert normalize_issue("1½") == "1.5"
    assert normalize_issue("Director's Cut") == "director'scut"


def test_identity_matches_partial_metadata_but_rejects_wrong_volume():
    wanted = ReleaseIdentity("Superman Annual: Year One Thousand", "1", "", "2026", "1", annual=True)
    candidate = ReleaseIdentity.from_mapping(
        {"series": "Superman Annual - Year One Thousand", "issue": "001", "year": 2026, "annual": True}
    )
    assert wanted.matches(candidate)
    assert wanted.key == ReleaseIdentity.from_mapping(wanted.__dict__).key
    assert not wanted.matches(ReleaseIdentity("Superman Annual: Year One Thousand", "1", year="2026", volume="2", annual=True))
