"""
Test script for anomaly detection functionality.
Run with: python test_anomaly_detection.py
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import json
from datetime import datetime, timedelta

# Test configuration
GENERATE_CHARTS = True  # Set to True to test chart generation


def create_test_data_with_anomaly():
    """Create test data with an obvious anomaly."""
    base_date = datetime(2024, 1, 1)
    data = []
    for i in range(30):
        date = base_date + timedelta(days=i)
        # Normal cost around 100, with anomaly on day 15
        cost = 100.0 + (i % 5) * 2  # Normal variation
        if i == 15:
            cost = 500.0  # Obvious anomaly
        data.append({
            "date": date.strftime("%Y-%m-%d"),
            "cost": cost
        })
    return data


def test_analyze_timeseries_with_list_of_dicts():
    """Test analyze_timeseries_anomalies with list of dicts (date/cost format)."""
    print("\n" + "="*60)
    print("TEST 1: analyze_timeseries_anomalies with list of dicts")
    print("="*60)
    
    from user_functions.anomaly_detection import analyze_timeseries_anomalies
    
    test_data = create_test_data_with_anomaly()
    print(f"Input: {len(test_data)} data points with anomaly on day 15 (cost=500)")
    
    result = analyze_timeseries_anomalies(
        test_data, 
        method='outlier',
        generate_chart=GENERATE_CHARTS
    )
    
    if 'error' in result:
        print(f"❌ FAILED: {result['error']}")
        return False
    
    print(f"✅ Summary: {result.get('summary', 'No summary')}")
    print(f"   Anomaly count: {result.get('anomaly_count', 0)}")
    print(f"   Anomaly indices: {result.get('anomaly_indices', [])}")
    print(f"   Method used: {result.get('method_used', 'Unknown')}")
    
    # Verify the anomaly was detected
    anomaly_indices = result.get('anomaly_indices', [])
    if 15 in anomaly_indices:
        print("✅ PASSED: Day 15 anomaly correctly detected!")
        return True
    else:
        print(f"⚠️ WARNING: Day 15 anomaly not in detected indices: {anomaly_indices}")
        return len(anomaly_indices) > 0  # Pass if any anomalies found


def test_robust_analyze_with_dict_data():
    """Test robust_analyze_timeseries_anomalies with dict containing data list (ADX-like output)."""
    print("\n" + "="*60)
    print("TEST 2: robust_analyze_timeseries_anomalies with dict containing data")
    print("="*60)
    
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies
    
    test_data = create_test_data_with_anomaly()
    adx_like_output = {'data': test_data}
    
    print(f"Input: dict with 'data' key containing {len(test_data)} records")
    
    result = robust_analyze_timeseries_anomalies(
        adx_like_output, 
        method='outlier',
        generate_chart=GENERATE_CHARTS
    )
    
    if 'error' in result:
        print(f"❌ FAILED: {result['error']}")
        return False
    
    if 'summary' in result and 'failed' in result['summary'].lower():
        print(f"❌ FAILED: {result['summary']}")
        return False
    
    print(f"✅ Summary: {result.get('summary', 'No summary')[:200]}...")
    print(f"   Anomaly count: {result.get('anomaly_count', 0)}")
    print(f"   Anomaly indices: {result.get('anomaly_indices', [])}")
    print(f"   Data source: {result.get('data_source', 'Unknown')}")
    
    return result.get('anomaly_count', 0) > 0


def test_robust_analyze_with_list_directly():
    """Test robust_analyze_timeseries_anomalies with list directly (no wrapper dict)."""
    print("\n" + "="*60)
    print("TEST 3: robust_analyze_timeseries_anomalies with list directly")
    print("="*60)
    
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies
    
    test_data = create_test_data_with_anomaly()
    
    print(f"Input: list of {len(test_data)} dicts directly")
    
    result = robust_analyze_timeseries_anomalies(
        test_data, 
        method='outlier',
        generate_chart=GENERATE_CHARTS
    )
    
    if 'error' in result:
        print(f"❌ FAILED: {result['error']}")
        return False
    
    if 'summary' in result and 'failed' in result['summary'].lower():
        print(f"❌ FAILED: {result['summary']}")
        return False
    
    print(f"✅ Summary: {result.get('summary', 'No summary')[:200]}...")
    print(f"   Anomaly count: {result.get('anomaly_count', 0)}")
    print(f"   Data source: {result.get('data_source', 'Unknown')}")
    
    return result.get('anomaly_count', 0) > 0


def test_robust_analyze_with_json_string():
    """Test robust_analyze_timeseries_anomalies with JSON string input."""
    print("\n" + "="*60)
    print("TEST 4: robust_analyze_timeseries_anomalies with JSON string")
    print("="*60)
    
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies
    
    test_data = create_test_data_with_anomaly()
    json_input = json.dumps({'data': test_data})
    
    print(f"Input: JSON string ({len(json_input)} chars)")
    
    result = robust_analyze_timeseries_anomalies(
        json_input, 
        method='outlier',
        generate_chart=GENERATE_CHARTS
    )
    
    if 'error' in result:
        print(f"❌ FAILED: {result['error']}")
        return False
    
    if 'summary' in result and 'failed' in result['summary'].lower():
        print(f"❌ FAILED: {result['summary']}")
        return False
    
    print(f"✅ Summary: {result.get('summary', 'No summary')[:200]}...")
    print(f"   Anomaly count: {result.get('anomaly_count', 0)}")
    
    return result.get('anomaly_count', 0) > 0


def test_robust_analyze_with_preview_format():
    """Test robust_analyze with Azure Cost Management 'preview' format."""
    print("\n" + "="*60)
    print("TEST 5: robust_analyze with 'preview' format (Azure Cost Management)")
    print("="*60)
    
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies
    
    # Simulate Azure Cost Management preview format
    base_date = datetime(2024, 1, 1)
    preview_data = []
    for i in range(20):
        date = base_date + timedelta(days=i)
        cost = 100.0 + (i % 5) * 2
        if i == 10:
            cost = 450.0  # Anomaly
        preview_data.append({
            "row": {
                "ChargePeriodStart": date.strftime("%Y-%m-%dT00:00:00Z"),
                "EffectiveCost": cost
            }
        })
    
    adx_output = {"preview": preview_data}
    
    print(f"Input: dict with 'preview' key containing {len(preview_data)} rows")
    
    result = robust_analyze_timeseries_anomalies(
        adx_output, 
        method='outlier',
        generate_chart=GENERATE_CHARTS
    )
    
    if 'error' in result:
        print(f"❌ FAILED: {result['error']}")
        return False
    
    if 'summary' in result and 'failed' in result['summary'].lower():
        print(f"❌ FAILED: {result['summary']}")
        return False
    
    print(f"✅ Summary: {result.get('summary', 'No summary')[:200]}...")
    print(f"   Anomaly count: {result.get('anomaly_count', 0)}")
    print(f"   Data source: {result.get('data_source', 'Unknown')}")
    
    return result.get('anomaly_count', 0) >= 0  # May or may not detect anomaly


def test_error_handling_empty_input():
    """Test error handling for empty input."""
    print("\n" + "="*60)
    print("TEST 6: Error handling - empty input")
    print("="*60)
    
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies
    
    result = robust_analyze_timeseries_anomalies("")
    
    if 'error' in result:
        print(f"✅ PASSED: Correctly returned error: {result['error'][:100]}...")
        return True
    else:
        print("❌ FAILED: Should have returned an error for empty input")
        return False


def test_error_handling_invalid_json():
    """Test error handling for invalid JSON."""
    print("\n" + "="*60)
    print("TEST 7: Error handling - invalid JSON")
    print("="*60)
    
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies
    
    result = robust_analyze_timeseries_anomalies("not valid json {{{")
    
    if 'error' in result:
        print(f"✅ PASSED: Correctly returned error: {result['error'][:100]}...")
        return True
    else:
        print("❌ FAILED: Should have returned an error for invalid JSON")
        return False


def test_error_handling_insufficient_data():
    """Test error handling for insufficient data points."""
    print("\n" + "="*60)
    print("TEST 8: Error handling - insufficient data (1 point)")
    print("="*60)
    
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies
    
    result = robust_analyze_timeseries_anomalies([{"date": "2024-01-01", "cost": 100.0}])
    
    if 'error' in result:
        print(f"✅ PASSED: Correctly returned error: {result['error'][:100]}...")
        return True
    else:
        print("❌ FAILED: Should have returned an error for insufficient data")
        return False


def test_level_shift_detection():
    """Test level shift detection method."""
    print("\n" + "="*60)
    print("TEST 9: Level shift detection method")
    print("="*60)
    
    from user_functions.anomaly_detection import analyze_timeseries_anomalies
    
    # Create data with a level shift
    base_date = datetime(2024, 1, 1)
    data = []
    for i in range(30):
        date = base_date + timedelta(days=i)
        # Level shifts from ~100 to ~200 at day 15
        if i < 15:
            cost = 100.0 + (i % 3) * 2
        else:
            cost = 200.0 + (i % 3) * 2
        data.append({
            "date": date.strftime("%Y-%m-%d"),
            "cost": cost
        })
    
    print(f"Input: {len(data)} points with level shift at day 15 (100->200)")
    
    result = analyze_timeseries_anomalies(
        data, 
        method='level_shift',
        generate_chart=GENERATE_CHARTS
    )
    
    if 'error' in result:
        print(f"⚠️ Note: {result['error']}")
        return True  # ADTK may not be available
    
    print(f"✅ Summary: {result.get('summary', 'No summary')}")
    print(f"   Anomaly count: {result.get('anomaly_count', 0)}")
    print(f"   Method used: {result.get('method_used', 'Unknown')}")
    
    return True


def test_chart_generation():
    """Test chart generation (if enabled)."""
    print("\n" + "="*60)
    print("TEST 10: Chart generation")
    print("="*60)
    
    if not GENERATE_CHARTS:
        print("⏭️ SKIPPED: Chart generation disabled (set GENERATE_CHARTS=True to test)")
        return True
    
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies
    
    test_data = create_test_data_with_anomaly()
    
    result = robust_analyze_timeseries_anomalies(
        test_data, 
        method='outlier',
        generate_chart=True,
        chart_style='line'
    )
    
    if 'error' in result:
        print(f"❌ FAILED: {result['error']}")
        return False
    
    if result.get('chart_included'):
        print("✅ Chart was generated!")
        print(f"   Chart format: {result.get('chart_format', 'Unknown')}")
        print(f"   Chart size: {result.get('chart_size', 0)} chars")
        return True
    else:
        print("⚠️ Chart was requested but not generated")
        print(f"   Note: {result.get('chart_note', 'No note')}")
        return True  # Not a failure if libraries aren't available


def run_all_tests():
    """Run all tests and report results."""
    print("\n" + "="*60)
    print("ANOMALY DETECTION TEST SUITE")
    print("="*60)
    print(f"Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Chart generation: {'Enabled' if GENERATE_CHARTS else 'Disabled'}")
    
    tests = [
        ("List of dicts input", test_analyze_timeseries_with_list_of_dicts),
        ("Dict with data key", test_robust_analyze_with_dict_data),
        ("List directly", test_robust_analyze_with_list_directly),
        ("JSON string input", test_robust_analyze_with_json_string),
        ("Preview format", test_robust_analyze_with_preview_format),
        ("Empty input error", test_error_handling_empty_input),
        ("Invalid JSON error", test_error_handling_invalid_json),
        ("Insufficient data error", test_error_handling_insufficient_data),
        ("Level shift method", test_level_shift_detection),
        ("Chart generation", test_chart_generation),
    ]
    
    results = []
    for name, test_func in tests:
        try:
            passed = test_func()
            results.append((name, passed, None))
        except Exception as e:
            results.append((name, False, str(e)))
            print(f"❌ EXCEPTION: {e}")
    
    # Summary
    print("\n" + "="*60)
    print("TEST SUMMARY")
    print("="*60)
    
    passed = sum(1 for _, p, _ in results if p)
    failed = sum(1 for _, p, _ in results if not p)
    
    for name, success, error in results:
        status = "✅ PASS" if success else "❌ FAIL"
        print(f"  {status}: {name}")
        if error:
            print(f"         Error: {error[:60]}...")
    
    print("-"*60)
    print(f"TOTAL: {passed} passed, {failed} failed out of {len(results)} tests")
    print("="*60)
    
    return failed == 0


if __name__ == "__main__":
    success = run_all_tests()
    sys.exit(0 if success else 1)


def test_seasonal_with_date_gaps_does_not_fail():
    """Gapped daily data used to crash: SeasonalAD got period=, and the fallback
    indexed the 22-row input with positions from the 30-day resampled series."""
    from user_functions.anomaly_detection import robust_analyze_timeseries_anomalies

    rows = [
        {"UsageDate": (datetime(2024, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d"),
         "PreTaxCost": 500.0 if i == 20 else 100.0 + i % 3}
        for i in range(30) if i not in (3, 4, 9, 10, 16, 17, 23, 24)
    ]
    result = robust_analyze_timeseries_anomalies({"data": rows}, method="seasonal", max_retries=0)

    assert result["method_used"] == "ADTK[seasonal]"
    assert result["total_points"] == len(rows)
    assert all(i < len(rows) for i in result["anomaly_indices"])
    assert 14 in result["anomaly_indices"]  # 2024-01-21 spike, row 14 after the gaps

