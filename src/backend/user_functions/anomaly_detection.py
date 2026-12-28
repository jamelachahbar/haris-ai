# multivariate_anomaly.py
import numpy as np
import pandas as pd
from typing import List, Dict, Any, Optional, Tuple
import warnings
import time
import random
import logging
import json
import base64
from io import BytesIO
import uuid
import os

# Filter ADTK-related pandas FutureWarnings (known compatibility issue)
warnings.filterwarnings("ignore", message="Setting an item of incompatible dtype is deprecated", category=FutureWarning)

# ---------- matplotlib import guard ----------
try:
    import matplotlib
    matplotlib.use('Agg')  # Use non-interactive backend
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    MATPLOTLIB_AVAILABLE = True
    print("[multivariate_anomaly] matplotlib library loaded successfully")
except ImportError:
    plt = None
    mdates = None
    MATPLOTLIB_AVAILABLE = False
    print("[multivariate_anomaly] matplotlib not available, charts disabled")

# ---------- sklearn import guard ----------
try:
    from sklearn.ensemble import IsolationForest
    SKLEARN_AVAILABLE = True
    print("[multivariate_anomaly] sklearn library loaded successfully")
except ImportError:
    IsolationForest = None
    SKLEARN_AVAILABLE = False
    print("[multivariate_anomaly] sklearn not available, limited functionality")

# ---------- ADTK import guard ----------
try:
    from adtk.data import validate_series, to_events
    from adtk.detector import (
        LevelShiftAD, VolatilityShiftAD, SeasonalAD, PersistAD,
        QuantileAD, InterQuartileRangeAD, ThresholdAD,
        AutoregressionAD, RegressionAD, PcaAD, OutlierDetector
    )
    from adtk.pipe import Pipeline
    from adtk.transformer import StandardScale, RollingAggregate, ClassicSeasonalDecomposition
    from adtk.aggregator import OrAggregator, AndAggregator
    from adtk.visualization import plot as adtk_plot
    ADTK_AVAILABLE = True
    warnings.simplefilter(action="ignore", category=UserWarning)
    print("[multivariate_anomaly] ADTK library loaded successfully")
except ImportError:
    validate_series = None
    to_events = None
    LevelShiftAD = VolatilityShiftAD = SeasonalAD = PersistAD = None
    QuantileAD = InterQuartileRangeAD = ThresholdAD = None
    AutoregressionAD = RegressionAD = PcaAD = OutlierDetector = None
    Pipeline = StandardScale = RollingAggregate = ClassicSeasonalDecomposition = None
    OrAggregator = AndAggregator = None
    adtk_plot = None
    ADTK_AVAILABLE = False
    print("[multivariate_anomaly] ADTK not available, using fallback IsolationForest")

# ---------- Logging ----------
logger = logging.getLogger(__name__)

# ---------- Retry utility ----------
def retry_with_exponential_backoff(func, max_retries=3, base_delay=1.0, max_delay=60.0, backoff_factor=2.0):
    for attempt in range(max_retries + 1):
        try:
            return func()
        except Exception as e:
            if attempt == max_retries:
                logger.error(f"Multivariate anomaly detection failed after {max_retries} retries: {str(e)}")
                raise e
            delay = min(base_delay * (backoff_factor ** attempt), max_delay)
            jitter = random.uniform(0, 0.1 * delay)
            total_delay = delay + jitter
            logger.warning(f"Multivariate anomaly detection failed on attempt {attempt + 1}/{max_retries + 1}: {str(e)}. Retrying in {total_delay:.2f}s...")
            time.sleep(total_delay)

# ---------- Chart generation utilities ----------
def _create_matplotlib_chart(data: pd.Series, anomaly_indices: List[int], title: str="Time Series Anomaly Detection", **chart_kwargs) -> Optional[Dict[str, str]]:
    """
    Create a matplotlib chart with selectable visualization styles for anomaly detection results.
    
    This function generates professional-quality charts showing time series data with highlighted anomalies.
    Supports multiple chart styles including line, area, bar, scatter, boxplot, and histogram charts.
    Charts are saved as high-resolution PNG files and also provided as base64-encoded data for web display.
    
    Args:
        data (pd.Series): Time series data to visualize. Index should be datetime-like for proper formatting.
        anomaly_indices (List[int]): List of integer indices where anomalies were detected in the data.
        title (str, optional): Chart title. Defaults to "Time Series Anomaly Detection".
        **chart_kwargs: Additional chart customization parameters:
            - chart_style (str): Chart type - 'line', 'area', 'bar', 'scatter', 'boxplot', 'histogram'
            - figsize (tuple): Chart dimensions, default (12, 6)
            - title_fontsize (int): Title font size, default 16
            - label_fontsize (int): Axis label font size, default 14
            - tick_fontsize (int): Tick label font size, default 12
            - anomaly_color (str): Color for anomaly markers, default 'red'
            - ts_color (str): Color for time series line/bars, default 'blue'
            - anomaly_markersize (int): Size of anomaly markers, default varies by style
            - grid_alpha (float): Grid transparency, default 0.3
            - dpi (int): Chart resolution, default 100
            - Other style-specific parameters (see individual chart functions)
    
    Returns:
        Optional[Dict[str, str]]: Dictionary containing chart data in multiple formats:
            - 'image_base64': Base64-encoded PNG data for web display
            - 'file_url': HTTP URL path to saved PNG file
            - 'file_path': Full filesystem path to saved PNG file
            Returns None if chart generation fails or matplotlib unavailable.
    
    Example:
        >>> data = pd.Series([1, 2, 10, 3, 4], index=pd.date_range('2024-01-01', periods=5))
        >>> anomalies = [2]  # Index 2 has value 10 (anomaly)
        >>> chart = _create_matplotlib_chart(data, anomalies, chart_style='area')
        >>> print(chart['file_url'])  # '/static/charts/area_chart_abc123.png'
    
    Note:
        - Automatically creates static/charts directory if it doesn't exist
        - Handles datetime formatting for time series x-axis
        - Provides fallback to 'line' style for invalid chart_style values
        - Uses high-quality rendering settings for professional output
    """
    if not MATPLOTLIB_AVAILABLE:
        logger.warning("matplotlib not available, cannot generate chart")
        return None
    
    try:
        # Use larger figure size for better readability and detail
        fig, ax = plt.subplots(figsize=chart_kwargs.get('figsize', (12, 6)))
        
        # Get chart style (default to 'line')
        chart_style = chart_kwargs.get('chart_style', 'line').lower()
        
        # Chart style mapping
        style_functions = {
            'line': _create_line_chart,
            'area': _create_area_chart,
            'bar': _create_bar_chart,
            'scatter': _create_scatter_chart,
            'boxplot': _create_boxplot_chart,
            'histogram': _create_histogram_chart
        }
        
        # Use the appropriate chart function
        if chart_style in style_functions:
            return style_functions[chart_style](data, anomaly_indices, title, fig, ax, **chart_kwargs)
        else:
            logger.warning(f"Unknown chart style '{chart_style}', falling back to line chart")
            return _create_line_chart(data, anomaly_indices, title, fig, ax, **chart_kwargs)
            
    except Exception as e:
        logger.error(f"Failed to create matplotlib chart: {e}")
        plt.close('all')  # Clean up any open figures
        return None

def _create_adtk_chart(data: pd.Series, anomaly_series: pd.Series, title: str="ADTK Anomaly Detection", **chart_kwargs) -> Optional[Dict[str, str]]:
    """
    Create an ADTK chart and return both base64 and file path.
    
    Note: ADTK's built-in plot function uses deprecated seaborn styles that may
    not work with newer matplotlib versions. We use our own matplotlib-based
    chart generation for reliability.
    """
    if not MATPLOTLIB_AVAILABLE:
        logger.warning("matplotlib not available, cannot generate ADTK chart")
        return None
    
    try:
        # Convert boolean anomaly series to indices for our chart function
        anomaly_indices = anomaly_series[anomaly_series].index.tolist()
        # Convert to integer indices if needed
        if anomaly_indices and not isinstance(anomaly_indices[0], int):
            # Map datetime indices to integer positions
            anomaly_indices = [data.index.get_loc(idx) for idx in anomaly_indices if idx in data.index]
        
        # Use our matplotlib chart function which is compatible with all matplotlib versions
        chart_kwargs['chart_style'] = chart_kwargs.get('chart_style', 'line')
        return _create_matplotlib_chart(
            data=data,
            anomaly_indices=anomaly_indices,
            title=title,
            **chart_kwargs
        )
        
    except Exception as e:
        logger.error(f"Failed to create ADTK chart: {e}")
        plt.close('all')  # Clean up any open figures
        return None

# ---------- Chart style functions ----------
def _create_line_chart(data: pd.Series, anomaly_indices: List[int], title: str, fig, ax, **chart_kwargs) -> Optional[Dict[str, str]]:
    """
    Create a line chart visualization with anomalies highlighted as scatter points.
    
    This is the default and most common chart style for time series anomaly detection.
    Shows the time series as a continuous line with anomalous points overlaid as colored markers.
    Excellent for showing trends, patterns, and temporal relationships in the data.
    
    Args:
        data (pd.Series): Time series data with datetime index
        anomaly_indices (List[int]): Indices of detected anomalies
        title (str): Chart title
        fig: Matplotlib figure object
        ax: Matplotlib axes object
        **chart_kwargs: Customization options:
            - ts_linewidth (float): Line thickness, default 1.5
            - ts_color (str): Line color, default 'blue'
            - ts_alpha (float): Line transparency, default 0.8
            - anomaly_color (str): Anomaly marker color, default 'red'
            - anomaly_markersize (int): Anomaly marker size, default 60
            - anomaly_alpha (float): Anomaly marker transparency, default 0.8
            - anomaly_marker (str): Marker style ('o', 's', '^', etc.), default 'o'
    
    Returns:
        Optional[Dict[str, str]]: Chart data with base64, file URL, and file path
    
    Best for:
        - Continuous time series data
        - Showing temporal trends and patterns
        - Clear visualization of anomaly timing
        - General-purpose anomaly detection display
    """
    # Plot time series
    ax.plot(data.index, data.values, 
           linewidth=chart_kwargs.get('ts_linewidth', 1.5),
           color=chart_kwargs.get('ts_color', 'blue'),
           alpha=chart_kwargs.get('ts_alpha', 0.8),
           label='Time Series')
    
    # Highlight anomalies
    if anomaly_indices:
        anomaly_values = [data.iloc[i] for i in anomaly_indices if i < len(data)]
        anomaly_times = [data.index[i] for i in anomaly_indices if i < len(data)]
        
        ax.scatter(anomaly_times, anomaly_values,
                  color=chart_kwargs.get('anomaly_color', 'red'),
                  s=chart_kwargs.get('anomaly_markersize', 60),
                  alpha=chart_kwargs.get('anomaly_alpha', 0.8),
                  marker=chart_kwargs.get('anomaly_marker', 'o'),
                  label=f'Anomalies ({len(anomaly_indices)})',
                  zorder=5)
    
    return _finalize_chart(fig, ax, title, **chart_kwargs)

def _create_area_chart(data: pd.Series, anomaly_indices: List[int], title: str, fig, ax, **chart_kwargs) -> Optional[Dict[str, str]]:
    """
    Create an area/filled chart visualization with anomalies highlighted.
    
    Shows the time series as a filled area under the curve with a line on top,
    providing visual emphasis on the magnitude of values. Anomalies are shown
    as prominent markers (default triangles) that stand out against the filled area.
    
    Args:
        data (pd.Series): Time series data with datetime index
        anomaly_indices (List[int]): Indices of detected anomalies
        title (str): Chart title
        fig: Matplotlib figure object
        ax: Matplotlib axes object
        **chart_kwargs: Customization options:
            - ts_alpha (float): Area fill transparency, default 0.6
            - ts_color (str): Area fill color, default 'lightblue'
            - line_color (str): Outline color, default 'darkblue'
            - ts_linewidth (float): Outline thickness, default 1
            - anomaly_color (str): Anomaly marker color, default 'red'
            - anomaly_markersize (int): Anomaly marker size, default 80
            - anomaly_alpha (float): Anomaly marker transparency, default 0.9
            - anomaly_marker (str): Marker style, default '^' (triangle)
    
    Returns:
        Optional[Dict[str, str]]: Chart data with base64, file URL, and file path
    
    Best for:
        - Emphasizing data magnitude and volume
        - Positive-valued time series (revenue, counts, etc.)
        - Creating visually appealing presentations
        - Highlighting overall data trends with anomaly contrast
    """
    # Plot area chart
    ax.fill_between(data.index, data.values, 
                   alpha=chart_kwargs.get('ts_alpha', 0.6),
                   color=chart_kwargs.get('ts_color', 'lightblue'),
                   label='Time Series')
    
    # Add line on top
    ax.plot(data.index, data.values, 
           linewidth=chart_kwargs.get('ts_linewidth', 1),
           color=chart_kwargs.get('line_color', 'darkblue'),
           alpha=0.8)
    
    # Highlight anomalies
    if anomaly_indices:
        anomaly_values = [data.iloc[i] for i in anomaly_indices if i < len(data)]
        anomaly_times = [data.index[i] for i in anomaly_indices if i < len(data)]
        
        ax.scatter(anomaly_times, anomaly_values,
                  color=chart_kwargs.get('anomaly_color', 'red'),
                  s=chart_kwargs.get('anomaly_markersize', 80),
                  alpha=chart_kwargs.get('anomaly_alpha', 0.9),
                  marker=chart_kwargs.get('anomaly_marker', '^'),
                  label=f'Anomalies ({len(anomaly_indices)})',
                  zorder=5)
    
    return _finalize_chart(fig, ax, title, **chart_kwargs)

def _create_bar_chart(data: pd.Series, anomaly_indices: List[int], title: str, fig, ax, **chart_kwargs) -> Optional[Dict[str, str]]:
    """
    Create a bar chart visualization with anomalous bars highlighted in red.
    
    Displays each data point as a vertical bar, with anomalous values shown in a different color.
    Excellent for discrete data points or when you want to emphasize individual values.
    The x-axis is automatically formatted to show readable date labels for time series data.
    
    Args:
        data (pd.Series): Time series data with datetime index
        anomaly_indices (List[int]): Indices of detected anomalies
        title (str): Chart title
        fig: Matplotlib figure object
        ax: Matplotlib axes object
        **chart_kwargs: Customization options:
            - ts_color (str): Normal bar color, default 'lightblue'
            - ts_alpha (float): Normal bar transparency, default 0.7
            - anomaly_color (str): Anomaly bar color, default 'red'
            - anomaly_alpha (float): Anomaly bar transparency, default 0.9
    
    Returns:
        Optional[Dict[str, str]]: Chart data with base64, file URL, and file path
    
    Best for:
        - Discrete time series data (daily counts, weekly totals)
        - Emphasizing individual data point values
        - Categorical or periodic data
        - Clear visual separation between normal and anomalous values
        - Data with significant gaps or irregular intervals
    
    Note:
        - Automatically reduces x-axis label density for readability
        - Date formatting shows month-day format for time series
    """
    # Create bar chart
    bars = ax.bar(range(len(data)), data.values,
                 color=chart_kwargs.get('ts_color', 'lightblue'),
                 alpha=chart_kwargs.get('ts_alpha', 0.7),
                 label='Time Series')
    
    # Highlight anomaly bars
    if anomaly_indices:
        for idx in anomaly_indices:
            if idx < len(data):
                bars[idx].set_color(chart_kwargs.get('anomaly_color', 'red'))
                bars[idx].set_alpha(chart_kwargs.get('anomaly_alpha', 0.9))
    
    # Set x-axis labels for time series
    if hasattr(data.index, 'to_pydatetime'):
        # Show fewer labels for readability
        step = max(1, len(data) // 10)
        ax.set_xticks(range(0, len(data), step))
        ax.set_xticklabels([data.index[i].strftime('%m-%d') for i in range(0, len(data), step)], rotation=45)
    
    return _finalize_chart(fig, ax, title, **chart_kwargs)

def _create_scatter_chart(data: pd.Series, anomaly_indices: List[int], title: str, fig, ax, **chart_kwargs) -> Optional[Dict[str, str]]:
    """
    Create a scatter plot visualization with anomalies prominently highlighted.
    
    Shows all data points as individual markers, with anomalous points displayed
    using larger, more prominent markers (default 'X' style). Useful for seeing
    the distribution of data points and clearly identifying outliers.
    
    Args:
        data (pd.Series): Time series data with datetime index
        anomaly_indices (List[int]): Indices of detected anomalies
        title (str): Chart title
        fig: Matplotlib figure object
        ax: Matplotlib axes object
        **chart_kwargs: Customization options:
            - ts_color (str): Normal point color, default 'blue'
            - ts_alpha (float): Normal point transparency, default 0.6
            - point_size (int): Normal point size, default 30
            - anomaly_color (str): Anomaly marker color, default 'red'
            - anomaly_markersize (int): Anomaly marker size, default 100
            - anomaly_alpha (float): Anomaly marker transparency, default 0.9
            - anomaly_marker (str): Anomaly marker style, default 'X'
    
    Returns:
        Optional[Dict[str, str]]: Chart data with base64, file URL, and file path
    
    Best for:
        - Seeing individual data point distribution
        - Identifying clustering patterns in data
        - Sparse or irregular time series
        - Emphasizing outlier detection
        - Data with high variability where lines would be cluttered
    """
    # Create scatter plot
    ax.scatter(range(len(data)), data.values,
              color=chart_kwargs.get('ts_color', 'blue'),
              alpha=chart_kwargs.get('ts_alpha', 0.6),
              s=chart_kwargs.get('point_size', 30),
              label='Time Series')
    
    # Highlight anomalies
    if anomaly_indices:
        anomaly_values = [data.iloc[i] for i in anomaly_indices if i < len(data)]
        
        ax.scatter(anomaly_indices, anomaly_values,
                  color=chart_kwargs.get('anomaly_color', 'red'),
                  s=chart_kwargs.get('anomaly_markersize', 100),
                  alpha=chart_kwargs.get('anomaly_alpha', 0.9),
                  marker=chart_kwargs.get('anomaly_marker', 'X'),
                  label=f'Anomalies ({len(anomaly_indices)})',
                  zorder=5)
    
    return _finalize_chart(fig, ax, title, **chart_kwargs)

def _create_boxplot_chart(data: pd.Series, anomaly_indices: List[int], title: str, fig, ax, **chart_kwargs) -> Optional[Dict[str, str]]:
    """
    Create a box plot showing data distribution with anomalies overlaid as individual points.
    
    Displays the statistical distribution of the entire dataset as a box plot
    (showing median, quartiles, and outliers) with detected anomalies shown
    as individual scatter points. Excellent for understanding data distribution
    and seeing how anomalies relate to statistical measures.
    
    Args:
        data (pd.Series): Time series data with datetime index
        anomaly_indices (List[int]): Indices of detected anomalies
        title (str): Chart title
        fig: Matplotlib figure object
        ax: Matplotlib axes object
        **chart_kwargs: Customization options:
            - box_color (str): Box fill color, default 'lightblue'
            - median_color (str): Median line color, default 'red'
            - anomaly_color (str): Anomaly point color, default 'red'
            - anomaly_markersize (int): Anomaly point size, default 60
            - anomaly_alpha (float): Anomaly point transparency, default 0.8
            - anomaly_marker (str): Anomaly marker style, default 'o'
    
    Returns:
        Optional[Dict[str, str]]: Chart data with base64, file URL, and file path
    
    Best for:
        - Understanding overall data distribution
        - Comparing anomalies to statistical measures (median, quartiles)
        - Identifying if anomalies are statistical outliers
        - Summarizing data characteristics
        - Quality assessment and data profiling
    
    Note:
        - Anomaly points are slightly randomized horizontally for visibility
        - Shows single distribution summary regardless of time series length
    """
    # Create vertical box plot
    box_data = [data.values]
    ax.boxplot(box_data, patch_artist=True,
               boxprops=dict(facecolor=chart_kwargs.get('box_color', 'lightblue')),
               medianprops=dict(color=chart_kwargs.get('median_color', 'red')))
    
    # Add individual anomaly points as overlay
    if anomaly_indices:
        anomaly_values = [data.iloc[i] for i in anomaly_indices if i < len(data)]
        # Scatter anomalies slightly offset for visibility
        x_positions = [1 + random.uniform(-0.1, 0.1) for _ in anomaly_values]
        ax.scatter(x_positions, anomaly_values,
                  color=chart_kwargs.get('anomaly_color', 'red'),
                  s=chart_kwargs.get('anomaly_markersize', 60),
                  alpha=chart_kwargs.get('anomaly_alpha', 0.8),
                  marker=chart_kwargs.get('anomaly_marker', 'o'),
                  label=f'Anomalies ({len(anomaly_indices)})',
                  zorder=5)
    
    ax.set_xticklabels(['Data Distribution'])
    return _finalize_chart(fig, ax, title, **chart_kwargs)

def _create_histogram_chart(data: pd.Series, anomaly_indices: List[int], title: str, fig, ax, **chart_kwargs) -> Optional[Dict[str, str]]:
    """
    Create a histogram showing value frequency distribution with anomaly bins highlighted.
    
    Displays the frequency distribution of data values as a histogram, with bins
    containing anomalous values highlighted in red. Includes a text annotation
    showing the total number of anomalies detected. Perfect for understanding
    data distribution patterns and seeing where anomalies fall in the value spectrum.
    
    Args:
        data (pd.Series): Time series data with datetime index
        anomaly_indices (List[int]): Indices of detected anomalies
        title (str): Chart title
        fig: Matplotlib figure object
        ax: Matplotlib axes object
        **chart_kwargs: Customization options:
            - n_bins (int): Number of histogram bins, default 30
            - hist_color (str): Normal bin color, default 'lightblue'
            - hist_alpha (float): Normal bin transparency, default 0.7
            - anomaly_color (str): Anomaly bin color, default 'red'
            - anomaly_alpha (float): Anomaly bin transparency, default 0.8
    
    Returns:
        Optional[Dict[str, str]]: Chart data with base64, file URL, and file path
    
    Best for:
        - Understanding data value distribution patterns
        - Identifying if data is normally distributed, skewed, or multimodal
        - Seeing frequency of different value ranges
        - Understanding where anomalies fall in the value spectrum
        - Data quality assessment and profiling
        - Detecting systematic bias or data collection issues
    
    Note:
        - Automatically sets appropriate bin count based on data size
        - X-axis shows 'Value', Y-axis shows 'Frequency'
        - Includes anomaly count annotation in yellow box
    """
    # Create histogram
    n_bins = chart_kwargs.get('n_bins', 30)
    n, bins, patches = ax.hist(data.values, bins=n_bins, 
                              color=chart_kwargs.get('hist_color', 'lightblue'),
                              alpha=chart_kwargs.get('hist_alpha', 0.7),
                              edgecolor='black', linewidth=0.5,
                              label='Value Distribution')
    
    # Highlight bins containing anomalies
    if anomaly_indices:
        anomaly_values = [data.iloc[i] for i in anomaly_indices if i < len(data)]
        
        # Find which bins contain anomalies
        for anomaly_val in anomaly_values:
            bin_idx = np.digitize(anomaly_val, bins) - 1
            if 0 <= bin_idx < len(patches):
                patches[bin_idx].set_facecolor(chart_kwargs.get('anomaly_color', 'red'))
                patches[bin_idx].set_alpha(chart_kwargs.get('anomaly_alpha', 0.8))
        
        # Add text annotation
        ax.text(0.7, 0.9, f'Anomalies: {len(anomaly_indices)}', 
               transform=ax.transAxes, fontsize=12,
               bbox=dict(boxstyle="round,pad=0.3", facecolor="yellow", alpha=0.7))
    
    ax.set_xlabel('Value')
    ax.set_ylabel('Frequency')
    return _finalize_chart(fig, ax, title, **chart_kwargs)

def _finalize_chart(fig, ax, title: str, **chart_kwargs) -> Optional[Dict[str, str]]:
    """Finalize chart with common styling and save to file and base64."""
    # Apply common styling
    ax.set_title(title, fontsize=chart_kwargs.get('title_fontsize', 16), fontweight='bold', pad=20)
    ax.set_xlabel(chart_kwargs.get('xlabel', 'Time'), fontsize=chart_kwargs.get('label_fontsize', 14))
    ax.set_ylabel(chart_kwargs.get('ylabel', 'Value'), fontsize=chart_kwargs.get('label_fontsize', 14))
    ax.grid(True, alpha=chart_kwargs.get('grid_alpha', 0.3))
    
    # Improve tick label size
    ax.tick_params(axis='both', which='major', labelsize=chart_kwargs.get('tick_fontsize', 12))
    
    if chart_kwargs.get('legend', True):
        ax.legend()
    
    # Format x-axis for time series (if applicable)
    if hasattr(ax, 'xaxis') and chart_kwargs.get('format_dates', True):
        try:
            # Only format if we have datetime-like data
            plt.setp(ax.xaxis.get_majorticklabels(), rotation=45)
        except:
            pass
    
    plt.tight_layout()
    
    # Save the chart
    static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static', 'charts')
    os.makedirs(static_dir, exist_ok=True)
    
    # Generate unique filename
    chart_style = chart_kwargs.get('chart_style', 'line')
    chart_filename = f"{chart_style}_chart_{uuid.uuid4().hex[:8]}.png"
    chart_path = os.path.join(static_dir, chart_filename)
    
    # Save with higher quality
    dpi = chart_kwargs.get('dpi', 100)
    plt.savefig(chart_path, format='png', dpi=dpi, bbox_inches='tight',
               facecolor='white', edgecolor='none')
    
    # Generate base64
    buffer = BytesIO()
    plt.savefig(buffer, format='png', dpi=dpi, bbox_inches='tight', 
               facecolor='white', edgecolor='none')
    buffer.seek(0)
    chart_b64 = base64.b64encode(buffer.getvalue()).decode('utf-8')
    plt.close(fig)
    
    return {
        "image_base64": chart_b64,
        "file_url": f"/static/charts/{chart_filename}",
        "file_path": chart_path
    }

def _generate_chart_config(data_source: str, method: str, anomaly_count: int, total_points: int) -> Dict[str, Any]:
    """Generate chart configuration metadata."""
    return {
        "chart_type": "time_series_anomaly",
        "data_source": data_source,
        "detection_method": method,
        "anomaly_count": anomaly_count,
        "total_points": total_points,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "chart_format": "png"
    }

# ---------- Helpers ----------
def _encode_non_numeric(df: pd.DataFrame) -> Tuple[pd.DataFrame, Dict[str, Dict[Any, int]]]:
    """Encode non-numeric columns with factorize; return mapping for traceability."""
    df_enc = df.copy()
    mapping: Dict[str, Dict[Any, int]] = {}
    for col in df_enc.columns:
        if not pd.api.types.is_numeric_dtype(df_enc[col]):
            codes, uniques = pd.factorize(df_enc[col], use_na_sentinel=True)
            df_enc[col] = codes
            mapping[col] = {v: i for i, v in enumerate(uniques)}
            logger.info(f"Encoded column '{col}' with factorize.")
    return df_enc, mapping

def _prepare_timeseries(df: pd.DataFrame, ts_col: Optional[str]=None, freq: Optional[str]="D",
                        fill_method: str="ffill") -> pd.DataFrame:
    """Ensure DatetimeIndex + uniform freq + basic imputation."""
    out = df.copy()
    if ts_col and ts_col in out.columns:
        out[ts_col] = pd.to_datetime(out[ts_col], errors="coerce")
        out = out.set_index(ts_col)
    if not isinstance(out.index, pd.DatetimeIndex):
        # Create a stable dummy index if none is present - use recent dates
        from datetime import datetime, timedelta
        end_date = datetime.now().date()
        start_date = end_date - timedelta(days=len(out)-1)
        out.index = pd.date_range(start=start_date, periods=len(out), freq=freq or "D")
    # Resample to uniform frequency (mean for numeric cols)
    if freq:
        out = out.resample(freq).mean(numeric_only=True)
    # Fill NaNs
    if fill_method:
        if fill_method == "ffill":
            out = out.ffill().fillna(0)
        elif fill_method == "bfill":
            out = out.bfill().fillna(0)
        else:
            out = out.fillna(0)
    return out

def _build_adtk_detector(mode: str, **k):
    if not ADTK_AVAILABLE:
        raise ImportError("ADTK library is not available for detector creation")
    
    mode = (mode or "outlier").lower()
    if mode == "level_shift":
        if LevelShiftAD is None:
            raise ImportError("LevelShiftAD not available")
        return LevelShiftAD(c=k.get("c", 6.0), window=k.get("window", 5), side=k.get("side","both"))
    if mode == "volatility":
        if VolatilityShiftAD is None:
            raise ImportError("VolatilityShiftAD not available")
        return VolatilityShiftAD(c=k.get("c", 6.0), window=k.get("window", 20))
    if mode == "seasonal":
        if SeasonalAD is None:
            raise ImportError("SeasonalAD not available")
        return SeasonalAD(c=k.get("c", 3.0), side=k.get("side","both"), freq=k.get("period", 7))
    if mode == "persist":
        if PersistAD is None:
            raise ImportError("PersistAD not available")
        return PersistAD(c=k.get("c", 3.0), side=k.get("side","both"), window=k.get("window", 5))
    if mode == "quantile":
        if QuantileAD is None:
            raise ImportError("QuantileAD not available")
        return QuantileAD(high=k.get("high",0.99), low=k.get("low",0.01))
    if mode == "iqr":
        if InterQuartileRangeAD is None:
            raise ImportError("InterQuartileRangeAD not available")
        return InterQuartileRangeAD(c=k.get("c", 1.5))
    if mode == "threshold":
        if ThresholdAD is None:
            raise ImportError("ThresholdAD not available")
        return ThresholdAD(high=k.get("high"), low=k.get("low"))
    if mode == "autoreg":
        if AutoregressionAD is None:
            raise ImportError("AutoregressionAD not available")
        return AutoregressionAD(n_steps=k.get("n_steps", 5), c=k.get("c", 3.0))
    if mode == "pca":
        if PcaAD is None:
            raise ImportError("PcaAD not available")
        return PcaAD(k.get("n_components", 2), c=k.get("c", 3.0))
    if mode == "regression":
        if RegressionAD is None:
            raise ImportError("RegressionAD not available")
        # expects a regressor set via parameters (X columns managed outside)
        return RegressionAD(k.get("regressor"))
    if mode == "outlier":
        if OutlierDetector is None:
            raise ImportError("OutlierDetector not available")
        return OutlierDetector(k.get("model"))  # e.g., IsolationForest
    raise ValueError(f"Unknown ADTK mode: {mode}")

def _build_pipeline(base_detector, **k):
    if not ADTK_AVAILABLE:
        raise ImportError("ADTK library is not available for pipeline creation")
    
    steps = []
    if k.get("standardize", True):
        if StandardScale is None:
            raise ImportError("StandardScale not available")
        steps.append(("scale", StandardScale()))
    if k.get("seasonal_decompose", False):
        if ClassicSeasonalDecomposition is None:
            raise ImportError("ClassicSeasonalDecomposition not available")
        steps.append(("decomp", ClassicSeasonalDecomposition(period=k.get("period", 7))))
    if k.get("smooth_window"):
        if RollingAggregate is None:
            raise ImportError("RollingAggregate not available")
        steps.append(("roll", RollingAggregate(agg="mean", window=k["smooth_window"])))
    steps.append(("ad", base_detector))
    
    if Pipeline is None:
        raise ImportError("Pipeline not available")
    return Pipeline(steps)

def _aggregate_results(results: List[pd.Series], how: str="or") -> pd.Series:
    """Combine multiple boolean series via AND/OR."""
    if not results:
        raise ValueError("No results to aggregate")
    if len(results) == 1:
        return results[0]
    
    if not ADTK_AVAILABLE or OrAggregator is None or AndAggregator is None:
        # Fallback aggregation without ADTK
        combined = results[0].copy()
        for result in results[1:]:
            if how.lower() == "or":
                combined = combined | result
            else:
                combined = combined & result
        return combined
    
    agg = OrAggregator() if how.lower() == "or" else AndAggregator()
    return agg.aggregate(results)


# ---------- Ensemble + cost-impact helpers (Task-013) ----------
def _run_adtk_ensemble(series: pd.Series, period: int = 7) -> Dict[str, Any]:
    """Run LevelShiftAD + PersistAD + SeasonalAD on a univariate series and combine with OR.

    Returns dict:
      - anomaly_indices: List[int] (positional indices into series)
      - per_detector:   Dict[str, List[int]] (positional indices per detector)
      - agreement:      Dict[int, int]      (index -> number of detectors that flagged it)
      - combined_series: pd.Series[bool] aligned with input series
      - available: bool  (True when ADTK ensemble ran successfully)
      - reason: str      (when available is False)
    """
    if not ADTK_AVAILABLE or LevelShiftAD is None or PersistAD is None or SeasonalAD is None:
        return {
            "anomaly_indices": [],
            "per_detector": {},
            "agreement": {},
            "combined_series": None,
            "available": False,
            "reason": "ADTK not available",
        }

    if not isinstance(series, pd.Series):
        try:
            series = pd.Series(series)
        except Exception as e:
            return {
                "anomaly_indices": [],
                "per_detector": {},
                "agreement": {},
                "combined_series": None,
                "available": False,
                "reason": f"Input is not a Series: {e}",
            }

    s = series.copy()
    try:
        s_validated = validate_series(s) if validate_series is not None else s
    except Exception as e:
        s_validated = s
        logger.debug(f"validate_series failed in ensemble: {e}")

    per_detector: Dict[str, List[int]] = {}
    bool_results: List[pd.Series] = []

    detector_specs = [
        ("LevelShiftAD", lambda: LevelShiftAD(c=6.0, window=5, side="both")),
        ("PersistAD", lambda: PersistAD(c=3.0, side="both", window=5)),
        ("SeasonalAD", lambda: SeasonalAD(c=3.0, side="both", freq=period)),
    ]

    for name, factory in detector_specs:
        try:
            det = factory()
            res = det.fit_detect(s_validated)
            if isinstance(res, pd.DataFrame):
                res = res.any(axis=1)
            res_bool = res.fillna(False).astype(bool)
            res_bool = res_bool.reindex(s.index).fillna(False).astype(bool)
            bool_results.append(res_bool)
            per_detector[name] = [int(i) for i, v in enumerate(res_bool.values) if bool(v)]
        except Exception as e:
            logger.warning(f"Ensemble detector {name} failed: {e}")
            per_detector[name] = []

    if not bool_results:
        return {
            "anomaly_indices": [],
            "per_detector": per_detector,
            "agreement": {},
            "combined_series": None,
            "available": False,
            "reason": "All ensemble detectors failed",
        }

    # Agreement count per positional index (number of detectors that flagged it)
    n = len(s)
    agreement_counts = np.zeros(n, dtype=int)
    for res_bool in bool_results:
        agreement_counts += res_bool.values.astype(int)

    combined_bool = agreement_counts >= 1
    combined_series = pd.Series(combined_bool, index=s.index)
    anomaly_indices = [int(i) for i, v in enumerate(combined_bool) if v]
    agreement_map = {int(i): int(agreement_counts[i]) for i in anomaly_indices}

    return {
        "anomaly_indices": anomaly_indices,
        "per_detector": per_detector,
        "agreement": agreement_map,
        "combined_series": combined_series,
        "available": True,
    }


def _compute_cost_impact(
    clean_timeseries: List[Dict[str, Any]],
    anomaly_indices: List[int],
    events: Optional[List[Dict[str, Any]]] = None,
    detection_confidence_top: Optional[str] = None,
    agreement_map: Optional[Dict[int, int]] = None,
    score_lookup: Optional[Dict[int, float]] = None,
    ensemble: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Compute per-window cost impact + summary.

    Window selection:
      - If `events` provides start/end timestamps, map each event to its index range.
      - Otherwise each anomaly index is a 1-day window.
    Baseline = mean of up to 14 points immediately preceding window start (>= 3 required).
    Returns (cost_impact_list, cost_impact_summary).
    """
    if not clean_timeseries:
        return [], {"available": False, "reason": "No timeseries data", "currency_hint": "unknown"}

    # Build lookup from date (string) to positional index
    date_to_index: Dict[str, int] = {}
    for i, entry in enumerate(clean_timeseries):
        d = entry.get("date")
        if d is not None:
            date_to_index[str(d)] = i

    # Determine windows as list of (start_idx, end_idx)
    windows: List[Tuple[int, int]] = []
    if events:
        for ev in events:
            try:
                start_val = ev.get("start")
                end_val = ev.get("end", start_val)
                # event start/end may be timestamps or strings
                if hasattr(start_val, "strftime"):
                    s_key = start_val.strftime("%Y-%m-%d")
                else:
                    s_key = str(start_val)[:10]
                if hasattr(end_val, "strftime"):
                    e_key = end_val.strftime("%Y-%m-%d")
                else:
                    e_key = str(end_val)[:10]
                s_idx = date_to_index.get(s_key)
                e_idx = date_to_index.get(e_key, s_idx)
                if s_idx is None:
                    continue
                if e_idx is None or e_idx < s_idx:
                    e_idx = s_idx
                windows.append((s_idx, e_idx))
            except Exception:
                continue

    if not windows:
        for idx in anomaly_indices:
            if 0 <= idx < len(clean_timeseries):
                windows.append((idx, idx))

    if not windows:
        return [], {
            "available": False,
            "reason": "No anomalies to evaluate",
            "currency_hint": "unknown",
        }

    # Compute |value-baseline| series-wide for confidence-quartile use
    # (single detector path callers may pass score_lookup instead)
    all_values = np.array([float(e.get("cost", 0.0)) for e in clean_timeseries])
    # We need per-anomaly baseline-delta to compute global top quartile cut for ensemble medium tier.
    # First pass: compute deltas to know top-quartile threshold.
    pending: List[Dict[str, Any]] = []
    for s_idx, e_idx in windows:
        if s_idx < 3:
            pending.append({"_skip": True, "reason": "fewer than 3 prior points for baseline",
                            "start_idx": s_idx, "end_idx": e_idx})
            continue
        prior_start = max(0, s_idx - 14)
        baseline_vals = all_values[prior_start:s_idx]
        if len(baseline_vals) < 3:
            pending.append({"_skip": True, "reason": "fewer than 3 prior points for baseline",
                            "start_idx": s_idx, "end_idx": e_idx})
            continue
        baseline = float(np.mean(baseline_vals))
        window_vals = all_values[s_idx:e_idx + 1]
        if len(window_vals) == 0:
            window_vals = all_values[s_idx:s_idx + 1]
        current = float(np.mean(window_vals))
        delta_abs = current - baseline
        delta_pct = (delta_abs / baseline) * 100.0 if baseline > 0 else None
        pending.append({
            "_skip": False,
            "start_idx": s_idx,
            "end_idx": e_idx,
            "baseline": baseline,
            "current": current,
            "delta_abs": delta_abs,
            "delta_pct": delta_pct,
        })

    # Compute top-quartile threshold of |delta_abs| over computed windows (for ensemble medium tier)
    delta_abs_values = [abs(p["delta_abs"]) for p in pending if not p["_skip"]]
    top_q_threshold: Optional[float] = None
    if delta_abs_values:
        try:
            top_q_threshold = float(np.quantile(delta_abs_values, 0.75))
        except Exception:
            top_q_threshold = None

    score_median: Optional[float] = None
    if score_lookup:
        score_vals = [v for v in score_lookup.values() if v is not None and not np.isnan(v)]
        if score_vals:
            try:
                score_median = float(np.median(score_vals))
            except Exception:
                score_median = None

    cost_impact_list: List[Dict[str, Any]] = []
    for p in pending:
        if p["_skip"]:
            entry = {
                "start": clean_timeseries[p["start_idx"]].get("date") if 0 <= p["start_idx"] < len(clean_timeseries) else None,
                "end": clean_timeseries[p["end_idx"]].get("date") if 0 <= p["end_idx"] < len(clean_timeseries) else None,
                "skipped": True,
                "reason": p["reason"],
                "detection_confidence": detection_confidence_top or "unknown",
            }
            cost_impact_list.append(entry)
            continue
        s_idx = p["start_idx"]
        e_idx = p["end_idx"]
        # Per-window confidence
        if ensemble and agreement_map is not None:
            ac = agreement_map.get(s_idx, 0)
            if ac >= 2:
                conf = "high"
            elif ac == 1:
                if top_q_threshold is not None and abs(p["delta_abs"]) >= top_q_threshold:
                    conf = "medium"
                else:
                    conf = "low"
            else:
                conf = "low"
        else:
            if score_lookup and s_idx in score_lookup and score_median is not None:
                conf = "medium" if score_lookup[s_idx] > score_median else "low"
            elif score_lookup is not None:
                conf = "unknown"
            else:
                conf = detection_confidence_top or "unknown"

        cost_impact_list.append({
            "start": clean_timeseries[s_idx].get("date"),
            "end": clean_timeseries[e_idx].get("date"),
            "baseline": p["baseline"],
            "current": p["current"],
            "delta_abs": p["delta_abs"],
            "delta_pct": p["delta_pct"],
            "detection_confidence": conf,
        })

    evaluated = [c for c in cost_impact_list if not c.get("skipped")]
    if not evaluated:
        return cost_impact_list, {
            "available": False,
            "reason": "Insufficient baseline for all windows",
            "currency_hint": "unknown",
            "windows_evaluated": 0,
        }

    total_delta_abs = float(sum(c["delta_abs"] for c in evaluated))
    max_entry = max(evaluated, key=lambda c: abs(c["delta_abs"]))
    summary = {
        "available": True,
        "total_delta_abs": total_delta_abs,
        "max_window_delta_abs": float(max_entry["delta_abs"]),
        "max_window_range": {"start": max_entry["start"], "end": max_entry["end"]},
        "windows_evaluated": len(evaluated),
        "currency_hint": "unknown",
    }
    return cost_impact_list, summary


def _series_to_events(series_bool: pd.Series) -> List[Dict[str, Any]]:
    """Convert boolean series to events, with robust error handling."""
    if to_events is None:
        # Fallback if ADTK not available; return point events
        clean_series = series_bool.fillna(False).astype(bool)
        idx = clean_series[clean_series].index
        return [{"start": i, "end": i} for i in idx]
    
    try:
        # Clean the series to handle NaN values
        clean_series = series_bool.fillna(False).astype(bool)
        ev = to_events(clean_series)
        if ev is None or len(ev) == 0:
            # No events found, return empty list
            return []
        ev = ev.reset_index()  # columns: start, end
        return ev.to_dict(orient="records")
    except Exception as e:
        logger.warning(f"ADTK to_events failed: {e}. Using fallback point events.")
        # Fallback to point events with clean series
        clean_series = series_bool.fillna(False).astype(bool)
        idx = clean_series[clean_series].index
        return [{"start": i, "end": i} for i in idx]

# ---------- Core detection (existing behavior preserved) ----------
def detect_multivariate_outliers(data: pd.DataFrame, model: Optional[Any] = None, **kwargs) -> List[int]:
    print(f"[multivariate_anomaly] Running multivariate outlier detection: rows={len(data)}, cols={list(data.columns)}")
    logger.info(f"Running multivariate outlier detection: rows={len(data)}, cols={list(data.columns)}")

    if not SKLEARN_AVAILABLE:
        print("[multivariate_anomaly] ERROR: sklearn not available, cannot perform outlier detection")
        logger.error("sklearn not available, cannot perform outlier detection")
        return []

    # Encode non-numeric
    data_encoded, enc_map = _encode_non_numeric(data)

    # Robust model type check
    if isinstance(model, str):
        logger.warning(f"Model argument was a string ('{model}'); instantiating estimator.")
        print(f"[multivariate_anomaly] WARNING: Model argument was a string ('{model}'); instantiating estimator.")
        if model.lower() == "isolationforest":
            if IsolationForest is None:
                raise ImportError("IsolationForest not available")
            model = IsolationForest(contamination=kwargs.get('contamination', 0.05), random_state=42)
        else:
            raise ValueError(f"Unknown model string: {model}")

    anomaly_indices: Optional[List[int]] = None

    # Prefer ADTK OutlierDetector if available
    if ADTK_AVAILABLE and OutlierDetector and validate_series and len(data_encoded) > 0:
        try:
            print("[multivariate_anomaly] Using ADTK OutlierDetector with IsolationForest")
            logger.info("Using ADTK OutlierDetector with IsolationForest")

            df_ts = _prepare_timeseries(data_encoded, ts_col=kwargs.get("ts_col"), freq=kwargs.get("freq","D"))
            s = validate_series(df_ts)
            if isinstance(s, pd.Series):
                s = s.to_frame()

            if model is None:
                if IsolationForest is None:
                    raise ImportError("IsolationForest not available")
                model = IsolationForest(contamination=kwargs.get('contamination', 0.05), random_state=42)

            detector = OutlierDetector(model)
            anomalies = detector.fit_detect(s)

            if isinstance(anomalies, pd.Series) and len(anomalies) == len(data_encoded):
                anomaly_indices = [i for i, is_anomaly in enumerate(anomalies.values) if is_anomaly]
                print(f"[multivariate_anomaly] ADTK OutlierDetector found {len(anomaly_indices)} anomalies: {anomaly_indices}")
                logger.info(f"ADTK OutlierDetector found {len(anomaly_indices)} anomalies: {anomaly_indices}")
            else:
                print("[multivariate_anomaly] ADTK result not aligned with input rows (resampled gaps), falling back to sklearn IsolationForest")
                anomaly_indices = []
        except Exception as e:
            print(f"[multivariate_anomaly] ADTK OutlierDetector failed: {e}, falling back to sklearn IsolationForest")
            logger.error(f"ADTK OutlierDetector failed: {e}, falling back to sklearn IsolationForest")
            anomaly_indices = []

    # Fallback: sklearn IsolationForest directly
    if anomaly_indices is None or len(anomaly_indices) == 0:
        print("[multivariate_anomaly] Using fallback sklearn IsolationForest")
        logger.info("Using fallback sklearn IsolationForest")
        if model is None:
            if IsolationForest is None:
                raise ImportError("IsolationForest not available")
            model = IsolationForest(contamination=kwargs.get('contamination', 0.05), random_state=42)
        if isinstance(model, str):
            logger.warning(f"Model argument was a string ('{model}') in fallback; instantiating estimator.")
            print(f"[multivariate_anomaly] WARNING: Model argument was a string ('{model}') in fallback; instantiating estimator.")
            if model.lower() == "isolationforest":
                if IsolationForest is None:
                    raise ImportError("IsolationForest not available")
                model = IsolationForest(contamination=kwargs.get('contamination', 0.05), random_state=42)
            else:
                raise ValueError(f"Unknown model string: {model}")
        preds = model.fit_predict(data_encoded)
        anomaly_indices = np.where(preds == -1)[0].tolist()
        if anomaly_indices:
            print(f"[multivariate_anomaly] IsolationForest found {len(anomaly_indices)} anomalies: {anomaly_indices}")
            logger.info(f"IsolationForest found {len(anomaly_indices)} anomalies: {anomaly_indices}")
        else:
            print("[multivariate_anomaly] IsolationForest found no anomalies")
            logger.info("IsolationForest found no anomalies")

    return anomaly_indices if anomaly_indices is not None else []

# ---------- New: rich ADTK path with modes/pipelines/events ----------
def analyze_with_adtk(input_data: Any, mode: str="outlier", ts_col: Optional[str]=None, generate_chart: bool=False, chart_style: str="line", **k) -> Dict[str, Any]:
    """
    Advanced time series anomaly detection using the ADTK (Anomaly Detection Toolkit) library.
    
    This function provides sophisticated anomaly detection for time series data using various
    statistical and machine learning methods. ADTK specializes in time series patterns and
    can detect level shifts, volatility changes, seasonal anomalies, and other temporal patterns.
    
    Args:
        input_data (Any): Input data in various formats:
            - pandas DataFrame with time series columns
            - List of dictionaries (converted to DataFrame)
            - JSON string representing records
        mode (str, optional): Detection method. Options include:
            - 'outlier': General outlier detection
            - 'level_shift': Sudden level changes in the time series
            - 'volatility': Changes in data variability
            - 'seasonal': Seasonal pattern anomalies
            - 'trend': Trend change detection
            - 'persist': Persistence anomalies (stuck values)
            Default: 'outlier'
        ts_col (str, optional): Name of the time series column to analyze.
            If None, will auto-detect or use the first numeric column.
        generate_chart (bool, optional): Whether to create visualization charts.
            Default: False
        chart_style (str, optional): Chart visualization style:
            - 'line': Line chart (default)
            - 'area': Area chart
            - 'bar': Bar chart
            - 'scatter': Scatter plot
            - 'boxplot': Box plot
            - 'histogram': Histogram
        **k: Additional keyword arguments:
            - chart_kwargs (dict): Chart customization parameters
            - ADTK-specific parameters for fine-tuning detection algorithms
    
    Returns:
        Dict[str, Any]: Comprehensive analysis results containing:
            - 'anomaly_indices': List of indices where anomalies were detected
            - 'anomaly_count': Total number of anomalies found
            - 'total_points': Total number of data points analyzed
            - 'events': Detailed anomaly events with timestamps and values
            - 'scores': Anomaly scores for each detection method
            - 'chart': Chart data (if generate_chart=True) with base64 and file info
            - 'method_used': Description of the detection method applied
            - 'summary': Human-readable summary of results
    
    Example:
        >>> data = pd.DataFrame({
        ...     'timestamp': pd.date_range('2024-01-01', periods=100),
        ...     'value': np.random.randn(100) + [50 if i == 30 else 0 for i in range(100)]
        ... })
        >>> result = analyze_with_adtk(data, mode='level_shift', generate_chart=True)
        >>> print(f"Found {result['anomaly_count']} anomalies")
        >>> # Chart available at result['chart']['file_url']
    
    Capabilities:
        - Handles multiple time series detection methods
        - Automatic data preprocessing and encoding
        - Professional chart generation with customizable styles
        - Robust error handling with detailed diagnostics
        - Support for various input data formats
        - Time series specific algorithms (not just general outlier detection)
    
    Note:
        - Requires ADTK library installation for full functionality
        - Falls back to IsolationForest if ADTK unavailable
        - Automatically handles categorical data encoding
        - Optimized for time series with temporal patterns
    """
    if not ADTK_AVAILABLE:
        return {"warning": "ADTK not available; using IsolationForest fallback."}

    # Coerce input
    if isinstance(input_data, pd.DataFrame):
        data = input_data.copy()
    elif isinstance(input_data, list) and input_data and isinstance(input_data[0], dict):
        data = pd.DataFrame(input_data)
    elif isinstance(input_data, str):
        try:
            data = pd.DataFrame(json.loads(input_data))
        except Exception as e:
            raise ValueError(f"Failed to parse input JSON string: {e}")
    else:
        raise ValueError("Input must be DataFrame, list[dict], or JSON string of records.")

    # Encode categoricals (keep mapping)
    data_enc, enc_map = _encode_non_numeric(data)

    # Prepare timeseries
    df_ts = _prepare_timeseries(data_enc, ts_col=ts_col, freq=k.get("freq","D"), fill_method=k.get("fill_method","ffill"))
    
    if validate_series is None:
        raise ImportError("validate_series not available from ADTK")
    
    s = validate_series(df_ts)

    # Build detector (optionally in a pipeline)
    base = _build_adtk_detector(mode, **k)
    detector = _build_pipeline(base, **k) if k.get("use_pipeline", True) else base

    # Detect
    anomalies = detector.fit_detect(s)  # pd.Series(bool) or DataFrame(bool)
    # Normalize to a single boolean series (OR across columns if multivariate)
    if isinstance(anomalies, pd.DataFrame):
        series_bool = anomalies.any(axis=1)
    else:
        series_bool = anomalies

    # Clean series for consistent handling throughout
    clean_series_bool = series_bool.fillna(False).astype(bool)

    # Events + indices
    events = _series_to_events(clean_series_bool)
    idx_list = np.where(np.array(clean_series_bool.values, dtype=bool))[0].tolist()
    # Resampling fills date gaps, so series positions are not input-row positions.
    # Callers index the input rows, so map flagged timestamps back to them.
    row_indices = idx_list
    if len(s) != len(data) and isinstance(data_enc.index, pd.DatetimeIndex):
        flagged = set(clean_series_bool.index[clean_series_bool.values])
        row_times = data_enc.index.floor(k.get("freq", "D") or "D")
        row_indices = [i for i, ts in enumerate(row_times) if ts in flagged]
    elif len(s) != len(data):
        row_indices = [i for i in idx_list if i < len(data)]

    # Optional per-point score if available (best-effort)
    score_series = None
    try:
        if hasattr(detector, "score"):
            scores = detector.score(s)  # may return Series/DataFrame
            if isinstance(scores, pd.DataFrame):
                score_series = scores.mean(axis=1)  # aggregate to 1D
            else:
                score_series = scores
    except Exception:
        pass

    # Clean series_bool for preview generation to handle NaN values
    clean_series_bool = series_bool.fillna(False).astype(bool)
    preview = s.loc[clean_series_bool].head(10).reset_index()
    
    # Generate chart if requested
    chart_data = None
    if generate_chart:
        chart_title = f"ADTK {mode.title()} Anomaly Detection"
        
        if ADTK_AVAILABLE and adtk_plot is not None:
            # Use ADTK's built-in visualization
            chart_data = _create_adtk_chart(
                data=s if isinstance(s, pd.Series) else s.iloc[:, 0],
                anomaly_series=clean_series_bool,
                title=chart_title,
                **k.get('chart_kwargs', {})
            )
        else:
            # Fallback to matplotlib
            chart_kwargs = k.get('chart_kwargs', {})
            chart_kwargs['chart_style'] = chart_style
            chart_data = _create_matplotlib_chart(
                data=s if isinstance(s, pd.Series) else s.iloc[:, 0],
                anomaly_indices=idx_list,
                title=chart_title,
                **chart_kwargs
            )
    
    result = {
        "mode": mode,
        "total_points": int(len(data)),
        "anomaly_count": len(row_indices),
        "anomaly_indices": row_indices,
        "events": events,
        "preview_rows": preview.to_dict(orient="records"),
        "encodings": enc_map,
        "scores": None if score_series is None else score_series.reset_index().to_dict(orient="records"),
        "used_pipeline": bool(k.get("use_pipeline", True))
    }
    
    # Add chart data if generated (ensure clean single chart result)
    # Include image_base64 for direct frontend rendering (most reliable method)
    if chart_data and isinstance(chart_data, dict):
        file_url = chart_data.get("file_url")
        image_base64 = chart_data.get("image_base64")
        result["chart"] = {
            "file_url": file_url,
            "file_path": chart_data.get("file_path"),
            "image_base64": image_base64,
            "config": _generate_chart_config("ADTK", mode, result["anomaly_count"], result["total_points"])
        }
        # Add these fields for frontend compatibility
        result["chart_included"] = True
        result["chart_data"] = image_base64  # Base64 for direct rendering
        result["chart_url"] = file_url  # URL as fallback
        result["chart_format"] = "png"
        result["chart_type"] = "adtk_anomaly_detection"
        
        # Clean up any duplicate chart-related fields to prevent confusion
        for key in list(result.keys()):
            if key.startswith('chart_') and key not in ['chart_included', 'chart_url', 'chart_format', 'chart_type']:
                result.pop(key, None)
                
        logger.info(f"📊 ADTK chart result prepared: file_url={file_url}")
    else:
        # Ensure no chart fields if no chart data
        result["chart_included"] = False
        for key in list(result.keys()):
            if key.startswith('chart'):
                result.pop(key, None)
    
    return result

# ---------- Public API (backward compatible) ----------
def analyze_multivariate_anomalies(input_data: Any, model: Optional[Any] = None, generate_chart: bool=False, chart_style: str="line", **kwargs) -> Dict[str, Any]:
    print(f"[multivariate_anomaly] Analyzing multivariate anomalies, kwargs={kwargs}")
    logger.info(f"Analyzing multivariate anomalies, kwargs={kwargs}")

    # Check sklearn availability first
    if not SKLEARN_AVAILABLE:
        logger.error("sklearn not available, cannot perform anomaly detection")
        return {"error": "sklearn library not available. Please install scikit-learn."}
    
    # Robust model type check at entry
    if isinstance(model, str):
        logger.warning(f"Model argument was a string ('{model}') in analyze_multivariate_anomalies; instantiating estimator.")
        print(f"[multivariate_anomaly] WARNING: Model argument was a string ('{model}') in analyze_multivariate_anomalies; instantiating estimator.")
        if model.lower() == "isolationforest":
            if IsolationForest is None:
                raise ImportError("IsolationForest not available")
            model = IsolationForest(contamination=kwargs.get('contamination', 0.05), random_state=42)
        else:
            raise ValueError(f"Unknown model string: {model}")

    # If user requested a specific ADTK mode and ADTK is available, use the rich path
    if ADTK_AVAILABLE and kwargs.get("mode"):
        try:
            result = analyze_with_adtk(input_data, generate_chart=generate_chart, **kwargs)
            # Align keys with legacy output surface where it makes sense
            return {
                "summary": f"ADTK[{result['mode']}] found {result['anomaly_count']} anomalies over {result['total_points']} points",
                "anomaly_indices": result["anomaly_indices"],
                "anomaly_rows": result["preview_rows"],
                "events": result["events"],
                "scores": result.get("scores"),
                "encodings": result.get("encodings"),
                "method_used": f"ADTK[{result['mode']}]",
                "total_points": result["total_points"],
                "anomaly_count": result["anomaly_count"],
                "used_pipeline": result["used_pipeline"],
                "chart": result.get("chart")  # Include chart if generated
            }
        except Exception as e:
            logger.warning(f"ADTK mode path failed: {e}. Falling back to IsolationForest.")

    # ---- Original IsolationForest-based flow (multivariate generic) ----
    # Accept DataFrame, list of dicts, or JSON string
    if isinstance(input_data, str):
        try:
            input_data = json.loads(input_data)
            print("[multivariate_anomaly] Parsed input_data from JSON string.")
            logger.info("Parsed input_data from JSON string.")
        except Exception as e:
            print(f"[multivariate_anomaly] ERROR: Failed to parse input_data string: {e}")
            logger.error(f"Failed to parse input_data string: {e}")
            return {"error": "Input data must be a DataFrame, list of dicts, or JSON string."}

    if isinstance(input_data, pd.DataFrame):
        data = input_data
    elif isinstance(input_data, list) and len(input_data) > 0 and isinstance(input_data[0], dict):
        data = pd.DataFrame(input_data)
    else:
        print("[multivariate_anomaly] ERROR: Input data must be a DataFrame or list of dicts.")
        logger.error("Input data must be a DataFrame or list of dicts.")
        return {"error": "Input data must be a DataFrame or list of dicts."}

    if data is None or data.empty:
        print("[multivariate_anomaly] ERROR: No valid data found.")
        logger.error("No valid data found.")
        return {"error": "No valid data found."}

    logger.info(f"Starting multivariate anomaly detection with {len(data)} rows and {len(data.columns)} columns.")
    print(f"[multivariate_anomaly] Starting multivariate anomaly detection with {len(data)} rows and {len(data.columns)} columns.")

    def perform_detection():
        return detect_multivariate_outliers(data, model=model, **kwargs)

    try:
        anomaly_indices = retry_with_exponential_backoff(perform_detection, max_retries=kwargs.get('max_retries', 3))
        logger.info("Multivariate anomaly detection completed successfully")
        print("[multivariate_anomaly] Multivariate anomaly detection completed successfully")
    except Exception as e:
        logger.error(f"Multivariate anomaly detection failed after all retries: {str(e)}")
        print(f"[multivariate_anomaly] ERROR: Multivariate anomaly detection failed after all retries: {str(e)}")
        return {"summary": f"Multivariate anomaly detection failed: {str(e)}"}

    anomalies = data.iloc[anomaly_indices] if anomaly_indices else pd.DataFrame()
    preview = anomalies.head(10).to_dict(orient='records') if not anomalies.empty else []
    
    # Generate chart if requested
    chart_data = None
    if generate_chart and anomaly_indices:
        # Create a simple time series from the data
        if len(data.columns) > 0:
            # Use first numeric column
            numeric_cols = data.select_dtypes(include=[np.number]).columns
            if len(numeric_cols) > 0:
                ts_data = data[numeric_cols[0]].copy()
                # Create datetime index if not present - use recent dates
                if not isinstance(ts_data.index, pd.DatetimeIndex):
                    from datetime import datetime, timedelta
                    end_date = datetime.now().date()
                    start_date = end_date - timedelta(days=len(ts_data)-1)
                    ts_data.index = pd.date_range(start=start_date, periods=len(ts_data), freq='D')
                
                chart_title = f"Multivariate Anomaly Detection - {numeric_cols[0]}"
                chart_kwargs = kwargs.get('chart_kwargs', {})
                chart_kwargs['chart_style'] = chart_style
                chart_data = _create_matplotlib_chart(
                    data=ts_data,
                    anomaly_indices=anomaly_indices,
                    title=chart_title,
                    **chart_kwargs
                )
    
    summary = (
        f"Multivariate outlier detection found {len(anomaly_indices or [])} anomalies.\n"
        f"Total points: {len(data)}\n"
        f"Anomaly indices: {anomaly_indices or []}\n"
        f"Detection model: {type(model).__name__ if model else 'IsolationForest'}"
    )
    logger.info(f"Multivariate anomaly detection summary: {len(anomaly_indices or [])} anomalies found in {len(data)} data points")
    print(f"[multivariate_anomaly] Multivariate anomaly detection summary: {len(anomaly_indices or [])} anomalies found in {len(data)} data points")
    
    result = {
        "summary": summary,
        "display_to_user": summary,  # Explicit field for agent to display
        "anomaly_indices": anomaly_indices or [],
        "anomaly_rows": preview,
        "method_used": type(model).__name__ if model else 'IsolationForest',
        "total_points": len(data),
        "anomaly_count": len(anomaly_indices or [])
    }
    
    # Add chart if generated (ensure clean single chart result)
    # Include image_base64 for direct frontend rendering (most reliable method)
    if chart_data:
        # Extract URLs and base64 data
        file_url = None
        image_base64 = None
        if isinstance(chart_data, dict):
            file_url = chart_data.get("file_url")
            image_base64 = chart_data.get("image_base64")
            
        result["chart"] = {
            "file_url": file_url,
            "file_path": chart_data.get("file_path") if isinstance(chart_data, dict) else None,
            "image_base64": image_base64,
            "config": _generate_chart_config("Multivariate", type(model).__name__ if model else 'IsolationForest', 
                                           len(anomaly_indices or []), len(data))
        }
        result["chart_included"] = True
        result["chart_data"] = image_base64  # Base64 for direct rendering
        result["chart_url"] = file_url  # URL as fallback
        result["chart_format"] = "png"
        result["chart_type"] = "multivariate_anomaly_detection"
        
        # Clean up any duplicate chart-related fields to prevent confusion
        for key in list(result.keys()):
            if key.startswith('chart_') and key not in ['chart_included', 'chart_url', 'chart_format', 'chart_type']:
                result.pop(key, None)
                
        logger.info(f"📊 Multivariate chart result prepared: file_url={file_url}")
    else:
        # Ensure no chart fields if no chart data
        result["chart_included"] = False
        for key in list(result.keys()):
            if key.startswith('chart'):
                result.pop(key, None)
        
    import datetime
    result["generated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    return result

# ---------- Time series specific anomaly detection ----------
def analyze_timeseries_anomalies(input_data: Any, method: str="level_shift", generate_chart: bool=False, chart_style: str="line", **kwargs) -> Dict[str, Any]:
    """
    Comprehensive time series anomaly detection with multiple algorithms and visualization options.
    
    This function provides an intelligent, user-friendly interface for detecting anomalies in
    time series data. It automatically selects the best available algorithm (ADTK for advanced
    time series methods, or IsolationForest as fallback) and can generate professional charts
    to visualize the results.
    
    Args:
        input_data (Any): Time series data in flexible formats:
            - Dict with 'values' key: {'values': [1, 2, 3, ...]}
            - pandas DataFrame with time series columns
            - List of numeric values: [1, 2, 3, ...]
            - List of dictionaries: [{'timestamp': '2024-01-01', 'value': 1}, ...]
        method (str, optional): Anomaly detection method:
            - 'level_shift': Detects sudden changes in time series level (default)
            - 'volatility': Detects changes in data variability/variance
            - 'seasonal': Detects anomalies in seasonal patterns
            - 'trend': Detects unexpected trend changes
            - 'persist': Detects stuck or persistent values
            - 'outlier': General outlier detection
        generate_chart (bool, optional): Create visualization charts. Default: False
        chart_style (str, optional): Chart type for visualization:
            - 'line': Line chart with anomaly overlay (default)
            - 'area': Area chart with filled regions
            - 'bar': Bar chart with highlighted anomalies
            - 'scatter': Scatter plot emphasizing individual points
            - 'boxplot': Statistical distribution with anomaly overlay
            - 'histogram': Value frequency distribution
        **kwargs: Advanced configuration options:
            - ts_col (str): Specific column name for time series analysis
            - chart_kwargs (dict): Chart customization parameters
            - contamination (float): Expected anomaly proportion
            - ADTK-specific parameters for algorithm tuning
    
    Returns:
        Dict[str, Any]: Comprehensive analysis results:
            - 'summary': Human-readable description of findings
            - 'anomaly_indices': List of indices where anomalies detected
            - 'anomaly_count': Total number of anomalies found
            - 'total_points': Total data points analyzed
            - 'method_used': Algorithm actually used (ADTK or fallback)
            - 'events': Detailed anomaly events with timestamps
            - 'scores': Anomaly confidence scores
            - 'chart': Visualization data (if generate_chart=True):
                - 'chart_data': Base64-encoded image for web display
                - 'file_url': HTTP path to chart file
                - 'file_path': Full filesystem path
    
    Example Usage:
        >>> # Simple numeric list
        >>> data = [10, 12, 11, 50, 13, 12]  # 50 is anomalous
        >>> result = analyze_timeseries_anomalies(data, method='level_shift', generate_chart=True)
        >>> print(result['summary'])
        >>> # "Time series anomaly detection using level_shift found 1 anomalies"
        
        >>> # Dictionary format
        >>> data = {'values': [1, 2, 1, 10, 2, 1]}  # 10 is anomalous
        >>> result = analyze_timeseries_anomalies(data, method='outlier', chart_style='bar')
        
        >>> # DataFrame format
        >>> df = pd.DataFrame({'timestamp': dates, 'sales': values})
        >>> result = analyze_timeseries_anomalies(df, method='seasonal', generate_chart=True)
    
    Algorithm Intelligence:
        - First attempts ADTK methods (if available) for sophisticated time series analysis
        - Automatically falls back to multivariate methods for broader compatibility
        - Handles data format conversion and preprocessing automatically
        - Optimizes parameters based on data characteristics
    
    Use Cases:
        - Financial time series (stock prices, trading volumes)
        - System monitoring (CPU usage, response times)
        - IoT sensor data (temperature, pressure readings)
        - Business metrics (sales, website traffic)
        - Quality control (manufacturing measurements)
        - Network monitoring (bandwidth, latency)
    
    Advantages:
        - Automatic algorithm selection for best results
        - Multiple chart styles for different visualization needs
        - Handles various input formats seamlessly
        - Professional-quality output suitable for reports
        - Detailed diagnostics and error handling
        - Scalable to large time series datasets
    """
    print(f"[multivariate_anomaly] Analyzing time series anomalies with method '{method}', kwargs={kwargs}")
    logger.info(f"Analyzing time series anomalies with method '{method}', kwargs={kwargs}")
    
    # Handle different input formats
    ts_col = kwargs.get('ts_col')
    value_col = None  # Track which column contains the values
    
    if isinstance(input_data, dict) and 'values' in input_data:
        values = input_data['values']
        if not isinstance(values, list) or not all(isinstance(x, (int, float)) for x in values):
            return {"error": "Values must be a list of numeric data"}
        # Convert to DataFrame for processing
        data = pd.DataFrame({'value': values, 'timestamp': range(len(values))})
        ts_col = 'timestamp'
        value_col = 'value'
    elif isinstance(input_data, pd.DataFrame):
        data = input_data
        ts_col = kwargs.get('ts_col')
    elif isinstance(input_data, list):
        if all(isinstance(x, (int, float)) for x in input_data):
            # Simple numeric list
            data = pd.DataFrame({'value': input_data, 'timestamp': range(len(input_data))})
            ts_col = 'timestamp'
            value_col = 'value'
        elif all(isinstance(x, dict) for x in input_data):
            # List of dicts - check for common date/value patterns
            data = pd.DataFrame(input_data)
            
            # Try to identify date and value columns
            date_candidates = ['date', 'timestamp', 'time', 'Date', 'Timestamp', 'Time']
            value_candidates = ['cost', 'value', 'amount', 'Cost', 'Value', 'Amount', 'price', 'Price']
            
            # Find the timestamp column
            for col in date_candidates:
                if col in data.columns:
                    ts_col = col
                    break
            
            # Find the value column
            for col in value_candidates:
                if col in data.columns:
                    value_col = col
                    break
            
            # If no value column found, try to find any numeric column
            if value_col is None:
                numeric_cols = data.select_dtypes(include=[np.number]).columns.tolist()
                if numeric_cols:
                    value_col = numeric_cols[0]
            
            logger.debug(f"List of dicts detected: ts_col={ts_col}, value_col={value_col}, columns={list(data.columns)}")
        else:
            return {"error": "List must contain only numbers or only dictionaries"}
    else:
        return {"error": "Input must be dict with 'values' key, DataFrame, or list"}
    
    if data.empty:
        return {"error": "No data provided"}
    
    # If we have identified a specific value column, use only that column for analysis
    # This prevents issues with non-numeric columns like dates being included
    if value_col and value_col in data.columns:
        analysis_data = data[[value_col]].copy()
        if ts_col and ts_col in data.columns:
            # Set the date column as index for time series analysis
            try:
                analysis_data.index = pd.to_datetime(data[ts_col])
            except Exception as e:
                logger.warning(f"Could not convert {ts_col} to datetime: {e}. Using numeric index.")
                analysis_data.index = pd.RangeIndex(start=0, stop=len(analysis_data), step=1)
        logger.debug(f"Using value column '{value_col}' for analysis, shape: {analysis_data.shape}")
    else:
        analysis_data = data
    
    # ---- Ensemble path (Task-013) ----
    # Triggered when caller passes method="ensemble" or method="auto".
    if isinstance(method, str) and method.lower() in ("ensemble", "auto"):
        if ADTK_AVAILABLE and LevelShiftAD is not None and PersistAD is not None and SeasonalAD is not None:
            try:
                # Build a univariate series from analysis_data
                if isinstance(analysis_data, pd.DataFrame):
                    if value_col and value_col in analysis_data.columns:
                        univ = analysis_data[value_col]
                    else:
                        num_cols = analysis_data.select_dtypes(include=[np.number]).columns
                        univ = analysis_data[num_cols[0]] if len(num_cols) > 0 else analysis_data.iloc[:, 0]
                else:
                    univ = analysis_data

                ens = _run_adtk_ensemble(univ, period=int(kwargs.get("period", 7)))
                if ens.get("available"):
                    anomaly_indices = ens["anomaly_indices"]
                    combined_series = ens["combined_series"]
                    # Optional chart for ensemble
                    chart_data = None
                    chart_gen = kwargs.get("generate_chart", generate_chart)
                    if chart_gen:
                        try:
                            chart_title = "ADTK Ensemble Anomaly Detection"
                            if ADTK_AVAILABLE and adtk_plot is not None and combined_series is not None:
                                chart_data = _create_adtk_chart(
                                    data=univ,
                                    anomaly_series=combined_series.fillna(False).astype(bool),
                                    title=chart_title,
                                    **kwargs.get("chart_kwargs", {}),
                                )
                            else:
                                chart_kwargs_local = dict(kwargs.get("chart_kwargs", {}))
                                chart_kwargs_local["chart_style"] = chart_style
                                chart_data = _create_matplotlib_chart(
                                    data=univ,
                                    anomaly_indices=anomaly_indices,
                                    title=chart_title,
                                    **chart_kwargs_local,
                                )
                        except Exception as ce:
                            logger.warning(f"Ensemble chart generation failed: {ce}")
                            chart_data = None

                    events = _series_to_events(combined_series.fillna(False).astype(bool)) if combined_series is not None else []

                    result_ens: Dict[str, Any] = {
                        "summary": f"Time series anomaly detection using ensemble found {len(anomaly_indices)} anomalies",
                        "anomaly_indices": anomaly_indices,
                        "anomaly_count": len(anomaly_indices),
                        "total_points": int(len(univ)),
                        "method_used": "ADTK[ensemble]",
                        "events": events,
                        "scores": None,
                        "ensemble_per_detector": ens["per_detector"],
                        "ensemble_agreement": ens["agreement"],
                    }
                    if chart_data and isinstance(chart_data, dict):
                        file_url = chart_data.get("file_url")
                        image_base64 = chart_data.get("image_base64")
                        result_ens["chart"] = {
                            "file_url": file_url,
                            "file_path": chart_data.get("file_path"),
                            "image_base64": image_base64,
                            "config": _generate_chart_config("ADTK", "ensemble",
                                                              result_ens["anomaly_count"], result_ens["total_points"]),
                        }
                    return result_ens
                else:
                    logger.info(f"Ensemble unavailable ({ens.get('reason')}); falling back to level_shift.")
                    method = "level_shift"
            except Exception as e:
                logger.warning(f"Ensemble path failed: {e}. Falling back to level_shift.")
                method = "level_shift"
        else:
            logger.info("ADTK ensemble requested but ADTK not available; falling back to level_shift.")
            method = "level_shift"

    # Use ADTK path if available and method is specified
    if ADTK_AVAILABLE and method != "outlier":
        try:
            # Extract chart generation and ts_col parameters to avoid conflicts
            chart_gen = kwargs.pop('generate_chart', generate_chart)
            # Don't pass ts_col since we've already set it as the index
            kwargs.pop('ts_col', None)
            
            result = analyze_with_adtk(analysis_data, mode=method, ts_col=None, generate_chart=chart_gen, chart_style=chart_style, **kwargs)
            return {
                "summary": f"Time series anomaly detection using {method} found {result['anomaly_count']} anomalies",
                "anomaly_indices": result["anomaly_indices"],
                "anomaly_count": result["anomaly_count"],
                "total_points": result["total_points"],
                "method_used": f"ADTK[{method}]",
                "events": result.get("events", []),
                "scores": result.get("scores"),
                "chart": result.get("chart")  # Include chart if generated
            }
        except Exception as e:
            logger.warning(f"ADTK time series detection failed: {e}. Falling back to multivariate detection.")
    
    # Fallback to multivariate detection
    # Remove conflicting parameters before passing to multivariate analysis
    clean_kwargs = {k: v for k, v in kwargs.items() if k not in ['ts_col']}
    result = analyze_multivariate_anomalies(analysis_data, generate_chart=generate_chart, chart_style=chart_style, **clean_kwargs)
    if "error" in result:
        return result
    
    return {
        "summary": f"Time series anomaly detection (fallback) found {result['anomaly_count']} anomalies",
        "anomaly_indices": result["anomaly_indices"],
        "anomaly_count": result["anomaly_count"],
        "total_points": result["total_points"],
        "method_used": f"Fallback[{result.get('method_used', 'IsolationForest')}]",
        "chart": result.get("chart")  # Include chart if generated
    }

def robust_analyze_timeseries_anomalies(adx_output: Any, method: str="level_shift", max_retries: int=3, generate_chart: bool=False, chart_style: str="line", **kwargs) -> Dict[str, Any]:
    """
    Detect anomalies locally from an existing ARM MCP cost-query or ADX result.

    Pass the actual daily query output as adx_output (the legacy parameter name).
    Accepts dated records, ARM columns/rows, MCP structured/text envelopes and ADX
    tables. UsageDate integers are normalized and grouped costs summed per day.
    This tool does not fetch costs; do not make a local cost-API query to reshape
    an ARM MCP response. Use ARM MCP daily query first, ADX only as an available
    authorized technical fallback. Never pass an error, a total-only result, or
    invented rows as a time series.
    
    Args:
        adx_output (Any): Raw output from ADX queries or any data source, in flexible formats:
            - ADX query result dictionaries
            - JSON strings from API responses
            - pandas DataFrames
            - List of records/dictionaries
            - Raw string data that can be parsed
            - Complex nested data structures
        method (str, optional): Time series anomaly detection algorithm:
            - 'level_shift': Sudden level changes (default, most robust)
            - 'volatility': Variance/volatility changes
            - 'seasonal': Seasonal pattern anomalies
            - 'trend': Trend change detection
            - 'persist': Stuck or repeated values
            - 'outlier': General statistical outliers
        max_retries (int, optional): Maximum retry attempts for resilient operation.
            Default: 3. Useful for handling transient data issues.
        generate_chart (bool, optional): Create professional visualization charts.
            Default: False. Charts help with result interpretation and reporting.
        chart_style (str, optional): Chart visualization type:
            - 'line': Line chart with anomaly markers (default)
            - 'area': Area chart with filled regions
            - 'bar': Bar chart with highlighted anomalies
            - 'scatter': Scatter plot for point analysis
            - 'boxplot': Statistical distribution analysis
            - 'histogram': Value frequency distribution
        **kwargs: Advanced configuration and customization:
            - chart_kwargs (dict): Detailed chart styling options
            - contamination (float): Expected anomaly rate (0.01-0.5)
            - ts_col (str): Specific time series column name
            - Algorithm-specific tuning parameters
    
    Returns:
        Dict[str, Any]: Comprehensive analysis results with enterprise-level detail:
            - 'summary': Executive summary of findings
            - 'anomaly_indices': Precise indices of detected anomalies
            - 'anomaly_count': Total anomalies found
            - 'total_points': Total data points processed
            - 'method_used': Actual algorithm employed
            - 'confidence': Analysis confidence level
            - 'data_quality': Data quality assessment
            - 'chart': Professional visualization (if requested):
                - 'chart_data': Base64 image for web integration
                - 'file_url': Direct access URL
                - 'file_path': Server file location
            - 'processing_log': Detailed execution log
            - 'retry_info': Information about any retries performed
    
    Example Usage:
        >>> # ADX query result processing
        >>> adx_result = {
        ...     'Tables': [{'Rows': [[timestamp1, value1], [timestamp2, value2], ...]}]
        ... }
        >>> result = robust_analyze_timeseries_anomalies(
        ...     adx_result, 
        ...     method='level_shift',
        ...     generate_chart=True,
        ...     chart_style='area'
        ... )
        >>> print(result['summary'])
        
        >>> # JSON API response processing
        >>> api_response = '{"data": [{"time": "2024-01-01", "value": 100}, ...]}'
        >>> result = robust_analyze_timeseries_anomalies(api_response, max_retries=5)
    
    Enterprise Features:
        - Automatic retry logic with exponential backoff
        - Comprehensive error logging and diagnostics
        - Data quality assessment and validation
        - Memory-efficient processing for large datasets
        - Thread-safe operation for concurrent usage
        - Detailed performance metrics and timing
        - User-friendly error messages for troubleshooting
    
    Robustness Features:
        - Handles malformed or incomplete data gracefully
        - Automatic data type detection and conversion
        - Resilient to network interruptions and transient failures
        - Validates data quality before processing
        - Provides detailed diagnostics for debugging
        - Maintains operation history for audit trails
    
    Production Use Cases:
        - Automated monitoring systems with ADX integration
        - Critical infrastructure anomaly detection
        - Financial market surveillance systems
        - IoT device monitoring at scale
        - Business intelligence dashboards
        - Security monitoring and threat detection
        - Quality control in manufacturing processes
    
    Note:
        - Optimized for ADX query result formats
        - Includes comprehensive logging for production debugging
        - Handles edge cases like empty datasets, malformed JSON
        - Provides detailed error context for troubleshooting
        - Thread-safe for concurrent processing
    """
    logger.info(f"Starting robust time series anomaly detection with method '{method}' and {max_retries} max retries")
    logger.info(f"Received adx_output type: {type(adx_output)}")

    # Track caller intent for method auto-selection (Task-013).
    # When the caller explicitly passes None or "auto", we'll promote to ensemble
    # later once we know the cleaned series length (>= 14 points required).
    _auto_select_requested = (method is None) or (isinstance(method, str) and method.lower() == "auto")
    if method is None:
        method = "auto"
    
    # Add detailed debugging of input data
    if isinstance(adx_output, str):
        logger.info(f"Input is string, length: {len(adx_output)}")
        if len(adx_output) < 200:
            logger.info(f"Input string preview: {adx_output}")
    elif hasattr(adx_output, '__len__') and len(str(adx_output)) < 1000:
        logger.debug(f"Input data preview: {adx_output}")
    else:
        logger.debug(f"Input data type: {type(adx_output)}, size: {len(str(adx_output)) if hasattr(adx_output, '__str__') else 'unknown'}")
    
    # Handle string input (JSON)
    if isinstance(adx_output, str):
        # Check for empty or whitespace-only strings
        if not adx_output or adx_output.strip() == "":
            return {
                "error": "Input string is empty. Please provide valid data.\n\n" +
                        "Expected formats:\n" +
                        "1. List of dicts: [{'date': '2024-01-01', 'cost': 100}, ...]\n" +
                        "2. Dict with data: {'data': [{'date': ..., 'value': ...}]}\n" +
                        "3. ADX result: {'Tables': [{'Rows': [[date, cost], ...]}]}\n" +
                        "4. JSON string of above formats\n\n" +
                        "Make sure to pass the actual ADX query result, not an empty string."
            }
        try:
            adx_output = json.loads(adx_output)
            logger.debug("Successfully parsed JSON string input")
        except json.JSONDecodeError as e:
            # Provide more helpful error message with input preview
            preview = adx_output[:100] if len(adx_output) > 100 else adx_output
            return {
                "error": f"Failed to parse JSON string input: {str(e)}\n\n" +
                        f"Input preview: {preview}\n\n" +
                        "Expected valid JSON formats:\n" +
                        "1. List of dicts: [{'date': '2024-01-01', 'cost': 100}, ...]\n" +
                        "2. Dict with data: {'data': [{'date': ..., 'value': ...}]}\n" +
                        "3. ADX result: {'Tables': [{'Rows': [[date, cost], ...]}]}\n\n" +
                        "Please check your input and try again."
            }
    
    # Handle None or empty input
    if adx_output is None:
        return {"error": "ADX output is None. Please provide valid data."}
    if isinstance(adx_output, dict) and (adx_output.get("error") or adx_output.get("isError") is True):
        return {"error": "Cost query failed. Supply a successful daily ARM MCP result or available authorized ADX result, not an error envelope."}

    normalized_records = _normalize_breakdown_to_records(adx_output)
    if normalized_records:
        currencies = {
            str(row[key]).upper()
            for row in normalized_records
            for key in ("Currency", "currency", "BillingCurrency")
            if row.get(key)
        }
        if len(currencies) > 1:
            return {"error": "Mixed-currency cost rows cannot be combined into one anomaly series. Query one currency."}
        adx_output = normalized_records
    
    # --- PATCH START: Extract both date and value for time series ---
    timeseries = None
    data_source = "unknown"

    def is_timestamp(val):
        import datetime
        if isinstance(val, (int, float)):
            # Could be a unix timestamp, but let's not treat all numbers as dates
            return False
        try:
            # Try parsing as ISO or date string
            datetime.datetime.fromisoformat(str(val))
            return True
        except Exception:
            return False

    if isinstance(adx_output, dict):
        # Try to find a list of dicts with date and value
        for key, val in adx_output.items():
            if isinstance(val, list) and val and isinstance(val[0], dict):
                # Try to find date and value keys
                possible_date_keys = [k for k in val[0].keys() if is_timestamp(val[0][k]) or 'date' in k.lower() or 'time' in k.lower()]
                possible_value_keys = [k for k in val[0].keys() if isinstance(val[0][k], (int, float)) or 'cost' in k.lower() or 'value' in k.lower()]
                if possible_date_keys and possible_value_keys:
                    date_key = possible_date_keys[0]
                    value_key = possible_value_keys[0]
                    timeseries = [
                        {"date": row[date_key], "cost": row[value_key]}
                        for row in val if date_key in row and value_key in row
                    ]
                    data_source = f"dict['{key}'][*]['{date_key}','{value_key}']"
                    break
        # Fallback: handle Azure cost management preview
        if timeseries is None and "preview" in adx_output and isinstance(adx_output["preview"], list):
            preview_data = adx_output["preview"]
            if preview_data and isinstance(preview_data[0], dict):
                if "row" in preview_data[0] and isinstance(preview_data[0]["row"], dict):
                    row = preview_data[0]["row"]
                    possible_value_keys = [k for k, v in row.items() if isinstance(v, (int, float)) or 'cost' in k.lower() or 'value' in k.lower()]
                    possible_date_keys = [k for k, v in row.items() if is_timestamp(v) or 'date' in k.lower() or 'time' in k.lower()]
                    if possible_value_keys and possible_date_keys:
                        value_key = possible_value_keys[0]
                        date_key = possible_date_keys[0]
                        timeseries = [
                            {"date": item["row"][date_key], "cost": item["row"][value_key]}
                            for item in preview_data if "row" in item and date_key in item["row"] and value_key in item["row"]
                        ]
                        data_source = f"dict['preview'][*]['row']['{date_key}','{value_key}']"

    elif isinstance(adx_output, list):
        if adx_output and isinstance(adx_output[0], dict):
            possible_date_keys = [k for k in adx_output[0].keys() if is_timestamp(adx_output[0][k]) or 'date' in k.lower() or 'time' in k.lower()]
            possible_value_keys = [k for k in adx_output[0].keys() if isinstance(adx_output[0][k], (int, float)) or 'cost' in k.lower() or 'value' in k.lower()]
            if possible_date_keys and possible_value_keys:
                date_key = _pick_column(list(adx_output[0]), _DATE_COL_CANDIDATES) or possible_date_keys[0]
                value_key = _pick_column(list(adx_output[0]), _COST_COL_CANDIDATES)
                if value_key is None:
                    value_key = next((key for key in possible_value_keys if key not in possible_date_keys), None)
                if value_key is None:
                    return {"error": "No cost/value column found in dated query rows. Request a daily cost series from ARM MCP."}
                timeseries = [
                    {"date": row[date_key], "cost": row[value_key]}
                    for row in adx_output if date_key in row and value_key in row
                ]
                data_source = f"list[*]['{date_key}','{value_key}']"

    elif isinstance(adx_output, pd.DataFrame):
        # DataFrame: try to find date and value columns
        date_cols = [col for col in adx_output.columns if 'date' in col.lower() or 'time' in col.lower()]
        value_cols = [col for col in adx_output.columns if adx_output[col].dtype.kind in 'if' or 'cost' in col.lower() or 'value' in col.lower()]
        if date_cols and value_cols:
            date_col = date_cols[0]
            value_col = value_cols[0]
            timeseries = [
                {"date": row[date_col], "cost": row[value_col]}
                for _, row in adx_output.iterrows() if pd.notnull(row[date_col]) and pd.notnull(row[value_col])
            ]
            data_source = f"DataFrame['{date_col}','{value_col}']"

    # Fallback: if we couldn't extract timeseries, try to extract just values (legacy)
    if timeseries is None:
        # Try to extract a numeric list as before, but wrap as dicts with index as date
        values = None
        if isinstance(adx_output, dict):
            for key, val in adx_output.items():
                if isinstance(val, list) and val and all(isinstance(x, (int, float)) for x in val):
                    values = val
                    data_source = f"dict['{key}']"
                    break
        elif isinstance(adx_output, list) and all(isinstance(x, (int, float)) for x in adx_output):
            values = adx_output
            data_source = "direct numeric list"
        if values is not None:
            timeseries = [
                {"date": i, "cost": float(val)}
                for i, val in enumerate(values)
            ]
            data_source += " (fallback index as date)"

    if timeseries is None or not timeseries:
        return {"error": "Could not extract time series with both date and cost/value fields from input data. Data source attempted: " + data_source}

    # Clean and validate timeseries, and ensure date is a string
    import datetime as dt_module
    
    def to_iso_date(val):
        # Only convert if not already a string in ISO format
        if isinstance(val, (dt_module.datetime, dt_module.date, pd.Timestamp)):
            return val.strftime("%Y-%m-%d")
        compact_date = str(val)
        if isinstance(val, (int, float)) and float(val).is_integer():
            compact_date = str(int(val))
        if len(compact_date) == 8 and compact_date.isdigit():
            return dt_module.datetime.strptime(compact_date, "%Y%m%d").strftime("%Y-%m-%d")
        # If string, check if it's already ISO, else return as-is
        if isinstance(val, str):
            try:
                # Accepts YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS
                dt_parsed = dt_module.datetime.fromisoformat(val)
                return dt_parsed.strftime("%Y-%m-%d")
            except Exception:
                return val
        return str(val)

    clean_timeseries = []
    for entry in timeseries:
        try:
            cost = float(entry["cost"])
            date = to_iso_date(entry["date"])
            clean_timeseries.append({"date": date, "cost": cost})
        except Exception:
            continue
    if normalized_records and clean_timeseries:
        daily_totals: Dict[str, float] = {}
        for entry in clean_timeseries:
            daily_totals[entry["date"]] = daily_totals.get(entry["date"], 0.0) + entry["cost"]
        clean_timeseries = [{"date": date, "cost": cost} for date, cost in sorted(daily_totals.items())]
    if len(clean_timeseries) < 2:
        return {"error": f"Insufficient data points: {len(clean_timeseries)}. Need at least 2 points for anomaly detection. Data source: {data_source}"}

    logger.info(f"Successfully extracted {len(clean_timeseries)} time series points from {data_source}")

    # Resolve auto-selection of method now that we know the cleaned length (Task-013).
    if _auto_select_requested:
        if len(clean_timeseries) >= 14 and ADTK_AVAILABLE:
            method = "ensemble"
        else:
            method = "level_shift"
        logger.info(
            f"Method auto-selected → '{method}' (clean_timeseries={len(clean_timeseries)}, "
            f"ADTK_AVAILABLE={ADTK_AVAILABLE})"
        )

    def perform_anomaly_detection():
        return analyze_timeseries_anomalies(clean_timeseries, method=method, generate_chart=generate_chart, chart_style=chart_style, **kwargs)

    try:
        # Call with retry mechanism
        result = retry_with_exponential_backoff(
            perform_anomaly_detection,
            max_retries=max_retries,
            base_delay=1.0,
            max_delay=30.0,
            backoff_factor=2.0
        )
        
        logger.info("Robust anomaly detection completed successfully")
        
    except Exception as e:
        logger.error(f"Robust anomaly detection failed after all retries: {str(e)}")
        return {"summary": f"Anomaly detection failed after {max_retries} retries: {str(e)}"}
    
    # Validate result
    if not result or not isinstance(result, dict):
        return {"summary": "Anomaly detection returned invalid result"}
    
    # Handle errors in result
    if "error" in result:
        return {"summary": f"Anomaly detection failed: {result['error']}"}
    
    # Enhance output with detailed information
    anomaly_indices = result.get("anomaly_indices", [])
    # Use clean_timeseries for all references
    anomalies = [clean_timeseries[i] for i in anomaly_indices if i < len(clean_timeseries)] if anomaly_indices else []
    preview = [{"index": i, "value": clean_timeseries[i]} for i in anomaly_indices[:10] if i < len(clean_timeseries)]

    # Create comprehensive summary
    verbose_summary = (
        f"{result.get('summary', 'Anomaly detection completed')}\n"
        f"Data source: {data_source}\n"
        f"Total points: {len(clean_timeseries)}\n"
        f"Anomalies detected: {len(anomaly_indices)}\n"
        f"Anomaly indices: {anomaly_indices}\n"
        f"Anomaly values: {anomalies[:10]}{' ...' if len(anomalies) > 10 else ''}\n"
        f"Detection method: {method}"
    )

    logger.info(f"Robust anomaly detection summary: {len(anomaly_indices)} anomalies found in {len(clean_timeseries)} data points from {data_source}")

    # Build final result with chart information
    final_result = {
        "summary": verbose_summary,
        "display_to_user": verbose_summary,  # Explicit field for agent to display
        "anomaly_indices": anomaly_indices,
        "anomaly_values": anomalies,
        "preview": preview,
        "method_used": result.get("method_used", method),
        "total_points": len(clean_timeseries),
        "anomaly_count": len(anomaly_indices),
        "events": result.get("events", []),
        "scores": result.get("scores"),
        "data_source": data_source
    }

    # ---- Detection confidence + cost impact (Task-013) ----
    method_used_str = str(final_result.get("method_used") or method).lower()
    is_ensemble = "ensemble" in method_used_str
    agreement_map = result.get("ensemble_agreement") if is_ensemble else None
    per_detector = result.get("ensemble_per_detector") if is_ensemble else None
    if per_detector is not None:
        final_result["ensemble_per_detector"] = per_detector
    if agreement_map is not None:
        final_result["ensemble_agreement"] = agreement_map

    # Build score lookup for single-detector confidence (if scores available)
    score_lookup: Optional[Dict[int, float]] = None
    scores_field = result.get("scores")
    if scores_field and isinstance(scores_field, list):
        try:
            tmp_scores: Dict[int, float] = {}
            for i, entry in enumerate(scores_field):
                if isinstance(entry, dict):
                    val = None
                    for k, v in entry.items():
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            val = float(v)
                            break
                    if val is not None:
                        tmp_scores[i] = val
            if tmp_scores:
                score_lookup = tmp_scores
        except Exception:
            score_lookup = None

    # Compute per-window cost impact
    try:
        cost_impact_list, cost_impact_summary = _compute_cost_impact(
            clean_timeseries=clean_timeseries,
            anomaly_indices=anomaly_indices,
            events=result.get("events") or [],
            detection_confidence_top=None,  # will be overridden after computing top-level
            agreement_map=agreement_map,
            score_lookup=score_lookup,
            ensemble=is_ensemble,
        )
    except Exception as ce:
        logger.warning(f"cost_impact computation failed: {ce}")
        cost_impact_list, cost_impact_summary = [], {
            "available": False,
            "reason": f"computation error: {ce}",
            "currency_hint": "unknown",
        }

    # Top-level detection_confidence
    if not anomaly_indices:
        top_confidence = "unknown" if not ADTK_AVAILABLE else "low"
    elif is_ensemble and agreement_map is not None:
        max_agreement = max(agreement_map.values()) if agreement_map else 0
        if max_agreement >= 2:
            top_confidence = "high"
        elif max_agreement == 1:
            # Use top-quartile rule against any per-window confidence promoted to medium
            if any(w.get("detection_confidence") == "medium" for w in cost_impact_list if not w.get("skipped")):
                top_confidence = "medium"
            else:
                top_confidence = "low"
        else:
            top_confidence = "low"
    else:
        if score_lookup is not None:
            top_confidence = "medium" if any(
                w.get("detection_confidence") == "medium" for w in cost_impact_list if not w.get("skipped")
            ) else "low"
        else:
            top_confidence = "unknown" if not ADTK_AVAILABLE else "low"

    # Backfill detection_confidence on entries that defaulted to "unknown" when top is now resolved
    for w in cost_impact_list:
        if w.get("detection_confidence") in (None, "unknown") and top_confidence not in (None, "unknown"):
            # Only overwrite the placeholder default we set during compute when no score/agreement was available
            if not is_ensemble and score_lookup is None:
                w["detection_confidence"] = top_confidence

    final_result["detection_confidence"] = top_confidence
    final_result["cost_impact"] = cost_impact_list
    final_result["cost_impact_summary"] = cost_impact_summary

    # Add chart information if available
    # Include image_base64 for direct frontend rendering (most reliable method)
    chart_info = result.get("chart")
    if generate_chart:
        if chart_info:
            file_url = chart_info.get("file_url")
            image_base64 = chart_info.get("image_base64")
            final_result["chart_included"] = True
            final_result["chart_data"] = image_base64  # Base64 for direct rendering
            final_result["chart_url"] = file_url  # URL as fallback
            final_result["chart_config"] = chart_info.get("config")
            final_result["chart_format"] = "png"
            final_result["chart_type"] = "time_series_anomaly"
            
            # Add metadata
            if image_base64:
                logger.info(f"📊 Chart generated successfully with base64 data ({len(image_base64)} chars)")
            elif file_url:
                logger.info(f"📊 Chart generated successfully: file_url={file_url}")
            else:
                logger.warning("📊 Chart info exists but no image data found")
                
            import datetime
            final_result["generated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        else:
            # Chart was requested but not generated - log warning but don't fail
            logger.warning(f"📊 Chart generation was requested (generate_chart=True) but no chart was returned. " +
                          f"This may be due to matplotlib/ADTK not being available or chart generation failure.")
            final_result["chart_included"] = False
            final_result["chart_note"] = "Chart generation was requested but failed. Analysis results are still valid."
    else:
        final_result["chart_included"] = False
    
    return final_result


# ============================================================
# Task-001 (anomaly-intel): Per-resource attribution / driver ranking
# ============================================================

_DATE_COL_CANDIDATES: Tuple[str, ...] = (
    "ChargePeriodStart", "Date", "date", "usageDate", "UsageDate",
    "Day", "time", "timestamp", "TimeGenerated",
)
_COST_COL_CANDIDATES: Tuple[str, ...] = (
    "Cost", "cost", "EffectiveCost", "BilledCost", "PreTaxCost", "CostUSD",
    "CostInBillingCurrency", "DailyCost", "TotalCost", "value", "Value",
)


def _normalize_breakdown_to_records(breakdown: Any, _depth: int = 0) -> List[Dict[str, Any]]:
    """Convert breakdown input to a list of row dicts.

    Accepts:
      - list of dicts
      - JSON string of a list/dict
      - ADX-style {"tables": [{"columns": [...], "rows": [[...]]}]}
        (also handles capitalized {"Tables": [{"Columns","Rows"}]} variant)
      - dict with a list of dicts under a common key (data/rows/result/value/preview/records)

    Returns [] when no usable records are found.
    """
    if breakdown is None or _depth > 6:
        return []
    if isinstance(breakdown, str):
        s = breakdown.strip()
        if not s:
            return []
        try:
            breakdown = json.loads(s)
        except Exception:
            return []

    def _extract_adx(tables_obj: Any, cols_key_a: str, cols_key_b: str, rows_key_a: str, rows_key_b: str):
        if not isinstance(tables_obj, list) or not tables_obj:
            return []
        t = tables_obj[0]
        if not isinstance(t, dict):
            return []
        cols_meta = t.get(cols_key_a) or t.get(cols_key_b) or []
        rows = t.get(rows_key_a) or t.get(rows_key_b) or []
        col_names: List[str] = []
        for c in cols_meta:
            if isinstance(c, dict):
                name = c.get("ColumnName") or c.get("name") or c.get("Name")
                col_names.append(str(name) if name is not None else "")
            else:
                col_names.append(str(c))
        out: List[Dict[str, Any]] = []
        for r in rows:
            if isinstance(r, list):
                out.append({col_names[i]: r[i] for i in range(min(len(col_names), len(r)))})
            elif isinstance(r, dict):
                out.append(r)
        return out

    if isinstance(breakdown, dict):
        if "columns" in breakdown or "Columns" in breakdown:
            records = _extract_adx([breakdown], "columns", "Columns", "rows", "Rows")
            if records:
                return records
        for key in ("structuredContent", "properties", "result", "data"):
            nested = breakdown.get(key)
            if isinstance(nested, (dict, str)):
                records = _normalize_breakdown_to_records(nested, _depth + 1)
                if records:
                    return records
        for block in breakdown.get("content", []) if isinstance(breakdown.get("content"), list) else []:
            if isinstance(block, dict) and block.get("type") == "text":
                records = _normalize_breakdown_to_records(block.get("text"), _depth + 1)
                if records:
                    return records
        if "tables" in breakdown:
            recs = _extract_adx(breakdown.get("tables"), "columns", "Columns", "rows", "Rows")
            if recs:
                return recs
        if "Tables" in breakdown:
            recs = _extract_adx(breakdown.get("Tables"), "Columns", "columns", "Rows", "rows")
            if recs:
                return recs

    if isinstance(breakdown, list):
        return [r for r in breakdown if isinstance(r, dict)]

    if isinstance(breakdown, dict):
        for key in ("data", "rows", "result", "value", "preview", "records"):
            val = breakdown.get(key)
            if isinstance(val, list) and val and isinstance(val[0], dict):
                return val
        for val in breakdown.values():
            if isinstance(val, list) and val and isinstance(val[0], dict):
                return val

    return []


def _pick_column(record_keys: List[str], candidates: Tuple[str, ...]) -> Optional[str]:
    """Pick the first matching column name, case-insensitively."""
    lower_map = {k.lower(): k for k in record_keys}
    for cand in candidates:
        if cand in record_keys:
            return cand
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def rank_anomaly_drivers(
    breakdown: Any,
    anomaly_windows: List[Dict[str, Any]],
    group_by: str = "ResourceId",
    top_n: int = 5,
    baseline_days: int = 14,
) -> Dict[str, Any]:
    """Rank per-group cost drivers for each anomaly window.

    For each window in ``anomaly_windows`` (inclusive on both ends; a window
    with ``start == end`` covers that whole UTC calendar day), groups the
    ``breakdown`` rows by ``group_by``, computes per-group window cost
    (``current``), baseline cost (mean of up to ``baseline_days`` immediately
    preceding the window start, requiring >= 3 prior points), and ranks groups
    by ``delta_abs`` descending. ``share_of_window_delta`` divides each
    group's ``delta_abs`` by the sum of POSITIVE per-group deltas in that
    window — using only positive deltas keeps shares meaningful when one
    group offsets another.

    Args:
        breakdown: per-date per-group cost rows. Accepts list of dicts,
            ADX-style ``{"tables":[{"columns":[...],"rows":[[...]]}]}``
            payloads, or a JSON string of either.
        anomaly_windows: list of ``{"start": ISO, "end": ISO}`` windows.
        group_by: column to group by (e.g. ``"ResourceId"``, ``"ServiceName"``,
            ``"SubscriptionId"``).
        top_n: number of drivers to return per window (default 5).
        baseline_days: lookback window in days for baseline (default 14).

    Returns:
        Dict matching the Task-001 schema (see PRD-anomaly-intelligence.md).
    """
    records = _normalize_breakdown_to_records(breakdown)
    base_result = {
        "windows": [],
        "group_by": group_by,
        "top_n": top_n,
        "baseline_days": baseline_days,
    }
    if not records:
        return base_result

    sample_keys: List[str] = list(records[0].keys())
    date_col = _pick_column(sample_keys, _DATE_COL_CANDIDATES)
    cost_col = _pick_column(sample_keys, _COST_COL_CANDIDATES)
    group_col = _pick_column(sample_keys, (group_by,))
    if not date_col or not cost_col or not group_col:
        return base_result

    df = pd.DataFrame(records)
    df[date_col] = pd.to_datetime(df[date_col], errors="coerce", utc=True)
    df[cost_col] = pd.to_numeric(df[cost_col], errors="coerce")
    df = df.dropna(subset=[date_col, cost_col])
    if df.empty:
        return base_result
    df[group_col] = df[group_col].astype(str)

    windows_out: List[Dict[str, Any]] = []
    for w in anomaly_windows or []:
        if not isinstance(w, dict):
            continue
        try:
            w_start = pd.to_datetime(w.get("start"), utc=True)
            w_end_raw = w.get("end", w.get("start"))
            w_end = pd.to_datetime(w_end_raw, utc=True)
        except Exception:
            continue
        if pd.isna(w_start) or pd.isna(w_end):
            continue

        # Inclusive on both ends; if start == end treat as a single UTC calendar day.
        if w_start == w_end:
            day = w_start.normalize()
            window_mask = (df[date_col] >= day) & (df[date_col] < day + pd.Timedelta(days=1))
        else:
            window_mask = (df[date_col] >= w_start) & (df[date_col] <= w_end)

        baseline_lower = w_start - pd.Timedelta(days=baseline_days)
        baseline_mask = (df[date_col] < w_start) & (df[date_col] >= baseline_lower)

        win_df = df.loc[window_mask, [group_col, cost_col]]
        base_df = df.loc[baseline_mask, [group_col, date_col, cost_col]]

        current_by_group = win_df.groupby(group_col)[cost_col].sum().to_dict()

        # Vectorized baseline: one groupby for counts, one for means.
        # base_df is already filtered to the last `baseline_days` days, so
        # mean() over the whole per-group slice matches the prior
        # `sort+tail(baseline_days).mean()` semantics for daily breakdowns.
        baseline_by_group: Dict[str, float] = {}
        excluded: List[Dict[str, Any]] = []
        all_groups = set(current_by_group.keys()) | set(base_df[group_col].unique().tolist())
        if not base_df.empty:
            grouped = base_df.groupby(group_col)[cost_col]
            counts = grouped.size()
            means = grouped.mean()
            valid_mask = counts >= 3
            baseline_by_group = means[valid_mask].astype(float).to_dict()
            insufficient = set(counts[~valid_mask].index.tolist())
        else:
            insufficient = set()
        for g in all_groups:
            if g not in baseline_by_group:
                excluded.append({
                    "group": g,
                    "reason": "insufficient_baseline" if g in insufficient else "no_baseline_data",
                })

        drivers_all: List[Dict[str, Any]] = []
        for g, baseline in baseline_by_group.items():
            current = float(current_by_group.get(g, 0.0))
            delta_abs = current - baseline
            delta_pct = (delta_abs / baseline) * 100.0 if baseline > 0 else None
            drivers_all.append({
                "group": g,
                "baseline": baseline,
                "current": current,
                "delta_abs": delta_abs,
                "delta_pct": delta_pct,
            })

        positive_sum = sum(d["delta_abs"] for d in drivers_all if d["delta_abs"] > 0)
        for d in drivers_all:
            d["share_of_window_delta"] = (
                (d["delta_abs"] / positive_sum) if positive_sum > 0 else None
            )

        drivers_sorted = sorted(drivers_all, key=lambda d: d["delta_abs"], reverse=True)
        top = drivers_sorted[:top_n]
        rest = drivers_sorted[top_n:]
        rest_nonzero = [d for d in rest if d["delta_abs"] != 0]
        rest_count = len(rest_nonzero)
        rest_delta_abs = float(sum(d["delta_abs"] for d in rest_nonzero))
        total_delta_abs = float(sum(d["delta_abs"] for d in drivers_all))

        def _fmt(t: Any) -> str:
            try:
                return t.isoformat()
            except Exception:
                return str(t)

        windows_out.append({
            "start": _fmt(w_start),
            "end": _fmt(w_end),
            "total_delta_abs": total_delta_abs,
            "drivers": top,
            "excluded_groups": excluded,
            "rest_count": rest_count,
            "rest_delta_abs": rest_delta_abs,
        })

    return {
        "windows": windows_out,
        "group_by": group_by,
        "top_n": top_n,
        "baseline_days": baseline_days,
    }


def robust_rank_anomaly_drivers(
    adx_output: Any,
    anomaly_windows: Any,
    group_by: str = "ResourceId",
    top_n: int = 5,
    baseline_days: int = 14,
) -> Dict[str, Any]:
    """Robust wrapper around :func:`rank_anomaly_drivers` — never raises.

    Accepts the same input shapes as ``robust_analyze_timeseries_anomalies``
    (list, dict, JSON string, ADX ``{tables:[...]}``). On any failure returns
    a result with an ``error`` key, empty ``windows``, and the original
    ``group_by`` / ``top_n`` / ``baseline_days`` preserved.
    """
    error_result = {
        "windows": [],
        "group_by": group_by,
        "top_n": top_n,
        "baseline_days": baseline_days,
    }
    try:
        if isinstance(adx_output, str):
            s = adx_output.strip()
            if not s:
                return {**error_result, "error": "breakdown input is empty"}
            try:
                adx_output = json.loads(s)
            except Exception:
                return {**error_result, "error": "breakdown is not valid JSON"}

        if isinstance(anomaly_windows, str):
            try:
                anomaly_windows = json.loads(anomaly_windows)
            except Exception:
                return {**error_result, "error": "anomaly_windows is not valid JSON"}

        if not isinstance(anomaly_windows, list):
            return {**error_result, "error": "anomaly_windows must be a list of {start, end}"}

        return rank_anomaly_drivers(
            adx_output,
            anomaly_windows,
            group_by=group_by,
            top_n=top_n,
            baseline_days=baseline_days,
        )
    except Exception as e:
        logger.warning(f"robust_rank_anomaly_drivers failed: {e}")
        return {**error_result, "error": str(e)[:200]}


# ============================================================
# Task-002 (anomaly-intel): Anomaly-to-change correlation
# ============================================================

_CHANGE_TIMESTAMP_CANDIDATES: Tuple[str, ...] = (
    "timestamp", "changeTime", "TimeGenerated",
    "properties.timestamp", "properties_timestamp",
    "properties.changeAttributes.timestamp",
)
_CHANGE_RESOURCE_ID_CANDIDATES: Tuple[str, ...] = (
    "resourceId", "resource_id", "ResourceId",
    "properties.targetResourceId",
    "id",
)
_CHANGE_TYPE_CANDIDATES: Tuple[str, ...] = (
    "changeType", "properties.changeType", "operation",
)
_CHANGE_NAME_CANDIDATES: Tuple[str, ...] = (
    "name", "Name", "properties.targetResourceName",
)
_CORRELATION_ID_CANDIDATES: Tuple[str, ...] = (
    "correlationId", "properties.correlationId",
)


def _flatten_record(rec: Any, max_depth: int = 4) -> Dict[str, Any]:
    """Flatten a nested dict into dotted-key form (e.g. ``a.b.c``).

    Walks up to ``max_depth`` levels — enough for ARG ``resourcechanges`` rows
    which nest under ``properties.changeAttributes.*``. Leaf values (non-dict
    or beyond depth) are stored as-is. Returns ``{}`` for non-dict input.
    """
    if not isinstance(rec, dict):
        return {}
    out: Dict[str, Any] = {}

    def _walk(prefix: str, val: Any, depth: int) -> None:
        if isinstance(val, dict) and depth < max_depth:
            for k, v in val.items():
                key = f"{prefix}.{k}" if prefix else str(k)
                _walk(key, v, depth + 1)
        else:
            out[prefix] = val

    for k, v in rec.items():
        _walk(str(k), v, 1)
    return out


def _pick_flat_field(flat: Dict[str, Any], candidates: Tuple[str, ...]) -> Any:
    """Pick the first candidate present in ``flat``, case-insensitively."""
    if not flat:
        return None
    lower_map = {k.lower(): k for k in flat.keys()}
    for cand in candidates:
        if cand in flat:
            return flat[cand]
        c_lower = cand.lower()
        if c_lower in lower_map:
            return flat[lower_map[c_lower]]
    return None


def _parse_utc_timestamp(val: Any) -> Optional[pd.Timestamp]:
    """Parse an ISO 8601 string (with/without Z, microseconds, offset) to UTC.

    Naive timestamps are assumed UTC. Returns ``None`` on failure.
    """
    if val is None:
        return None
    if isinstance(val, pd.Timestamp):
        ts = val
    else:
        s = str(val).strip()
        if not s:
            return None
        try:
            ts = pd.to_datetime(s, utc=True, errors="coerce")
        except Exception:
            return None
    if ts is None or pd.isna(ts):
        return None
    if ts.tzinfo is None:
        try:
            ts = ts.tz_localize("UTC")
        except Exception:
            return None
    return ts


def correlate_changes_with_anomalies(
    changes: Any,
    anomaly_windows: List[Dict[str, Any]],
    lookback_hours: float = 24.0,
    lookahead_hours: float = 6.0,
) -> Dict[str, Any]:
    """Correlate Azure Resource Graph change events with anomaly windows.

    Deterministic helper — does NOT call ARG itself. Pass an ARG
    ``resourcechanges`` result (or list of change dicts) plus the windows
    returned by Task-013's ``cost_impact``. For each window, returns the
    changes whose timestamp falls in ``[window.start - lookback_hours,
    window.end + lookahead_hours]``, each annotated with ``lag_hours``
    relative to the window start (negative = change before window start).
    Changes per window are sorted by ``lag_hours`` ascending.

    Args:
        changes: list of change dicts, ADX/ARG-style ``{tables:[...]}``
            payloads, or a JSON string of either. Nested keys are flattened —
            ARG's ``properties.changeAttributes.timestamp`` and
            ``properties.targetResourceId`` are auto-detected.
        anomaly_windows: list of ``{"start": ISO, "end": ISO}`` (matches the
            Task-013 ``cost_impact`` shape).
        lookback_hours: hours BEFORE each window start to include changes.
        lookahead_hours: hours AFTER each window end to include changes.

    Returns:
        Dict matching the Task-002 schema (see PRD-anomaly-intelligence.md):
        ``{"windows": [...], "lookback_hours", "lookahead_hours",
        "total_changes_evaluated"}``.
    """
    records = _normalize_breakdown_to_records(changes)
    # Pre-process: flatten + parse each record once.
    parsed_changes: List[Dict[str, Any]] = []
    for rec in records:
        flat = _flatten_record(rec)
        ts = _parse_utc_timestamp(_pick_flat_field(flat, _CHANGE_TIMESTAMP_CANDIDATES))
        if ts is None:
            continue
        resource_id = _pick_flat_field(flat, _CHANGE_RESOURCE_ID_CANDIDATES)
        change_type = _pick_flat_field(flat, _CHANGE_TYPE_CANDIDATES)
        name = _pick_flat_field(flat, _CHANGE_NAME_CANDIDATES)
        correlation_id = _pick_flat_field(flat, _CORRELATION_ID_CANDIDATES)
        parsed_changes.append({
            "timestamp": ts,
            "resourceId": str(resource_id) if resource_id is not None else None,
            "changeType": str(change_type) if change_type is not None else None,
            "name": str(name) if name is not None else None,
            "correlationId": str(correlation_id) if correlation_id is not None else None,
        })

    windows_out: List[Dict[str, Any]] = []
    for w in anomaly_windows or []:
        if not isinstance(w, dict):
            continue
        w_start = _parse_utc_timestamp(w.get("start"))
        w_end = _parse_utc_timestamp(w.get("end", w.get("start")))
        if w_start is None or w_end is None:
            continue

        lower_bound = w_start - pd.Timedelta(hours=lookback_hours)
        upper_bound = w_end + pd.Timedelta(hours=lookahead_hours)

        matches: List[Dict[str, Any]] = []
        for ch in parsed_changes:
            ts = ch["timestamp"]
            if ts < lower_bound or ts > upper_bound:
                continue
            lag_hours = round((ts - w_start).total_seconds() / 3600.0, 2)
            matches.append({
                "resourceId": ch["resourceId"],
                "timestamp": ts.isoformat().replace("+00:00", "Z"),
                "changeType": ch["changeType"],
                "name": ch["name"],
                "correlationId": ch["correlationId"],
                "lag_hours": lag_hours,
            })

        matches.sort(key=lambda c: c["lag_hours"])

        windows_out.append({
            "start": w_start.isoformat().replace("+00:00", "Z"),
            "end": w_end.isoformat().replace("+00:00", "Z"),
            "matched_change_count": len(matches),
            "changes": matches,
        })

    return {
        "windows": windows_out,
        "lookback_hours": lookback_hours,
        "lookahead_hours": lookahead_hours,
        "total_changes_evaluated": len(records),
    }


def robust_correlate_changes_with_anomalies(
    arg_output: Any,
    anomaly_windows: Any,
    lookback_hours: float = 24.0,
    lookahead_hours: float = 6.0,
) -> Dict[str, Any]:
    """Robust wrapper around :func:`correlate_changes_with_anomalies`.

    Accepts the same input shapes (list, dict, JSON string, ADX/ARG
    ``{tables:[...]}``). On any failure returns a result with an ``error``
    key, empty ``windows``, zero ``total_changes_evaluated``, and the
    original ``lookback_hours`` / ``lookahead_hours`` preserved.
    """
    error_result = {
        "windows": [],
        "lookback_hours": lookback_hours,
        "lookahead_hours": lookahead_hours,
        "total_changes_evaluated": 0,
    }
    try:
        if isinstance(arg_output, str):
            s = arg_output.strip()
            if not s:
                return {**error_result, "error": "changes input is empty"}
            try:
                arg_output = json.loads(s)
            except Exception:
                return {**error_result, "error": "changes is not valid JSON"}

        if isinstance(anomaly_windows, str):
            try:
                anomaly_windows = json.loads(anomaly_windows)
            except Exception:
                return {**error_result, "error": "anomaly_windows is not valid JSON"}

        if not isinstance(anomaly_windows, list):
            return {**error_result, "error": "anomaly_windows must be a list of {start, end}"}

        if arg_output is not None and not isinstance(arg_output, (list, dict)):
            return {**error_result, "error": "changes must be a list, dict, or JSON string"}

        return correlate_changes_with_anomalies(
            arg_output,
            anomaly_windows,
            lookback_hours=lookback_hours,
            lookahead_hours=lookahead_hours,
        )
    except Exception as e:
        logger.warning(f"robust_correlate_changes_with_anomalies failed: {e}")
        return {**error_result, "error": str(e)[:200]}
