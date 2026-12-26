"""
Selenium driver pool: one pooled Chrome per worker thread, plus the page-wait helper.
"""

import atexit
import logging
import threading

logger = logging.getLogger(__name__)


_thread_local = threading.local()


_driver_registry = []


_driver_registry_lock = threading.Lock()


_chromedriver_path = None


_chromedriver_resolved = False


_chromedriver_lock = threading.Lock()


def _get_chromedriver_path():
    """
    Resolve the chromedriver path once per process, under a lock.

    ChromeDriverManager().install() checks the network for the latest version and
    unpacks the binary. Called from every worker thread on every browser launch, it
    was slow when the network was flaky and made threads fight over the same file
    (WinError 5 'Access is denied'). Returns None if it can't be resolved, in which
    case the caller falls back to Selenium Manager.
    """
    global _chromedriver_path, _chromedriver_resolved
    with _chromedriver_lock:
        if _chromedriver_resolved:
            return _chromedriver_path
        try:
            from webdriver_manager.chrome import ChromeDriverManager
            _chromedriver_path = ChromeDriverManager().install()
        except Exception as e:
            logger.warning(f"chromedriver download/check failed ({e}); using Selenium Manager")
            _chromedriver_path = None
        _chromedriver_resolved = True
        return _chromedriver_path


def _launch_driver(headless: bool = True):
    """Launch a brand-new Chrome WebDriver instance."""
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-infobars")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--log-level=3")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
    options.add_experimental_option("excludeSwitches", ["enable-logging"])

    driver_path = _get_chromedriver_path()
    if driver_path:
        driver = webdriver.Chrome(service=Service(driver_path), options=options)
    else:
        driver = webdriver.Chrome(options=options)  # Selenium Manager fallback

    driver.set_page_load_timeout(30)
    driver.set_script_timeout(30)
    # Default HTTP read timeout to chromedriver is 120s x 3 retries; a wedged browser
    # then blocks a worker for ~8 minutes per call. Cap it.
    try:
        executor = driver.command_executor
        if hasattr(executor, "_client_config"):
            executor._client_config.timeout = 45
        elif hasattr(executor, "set_timeout"):
            executor.set_timeout(45)
    except Exception:
        pass
    return driver


def wait_for_content(driver, timeout: float, css: str = "a", min_count: int = 5):
    """Wait until the page is loaded AND at least `min_count` elements match `css`.

    Replaces a blind time.sleep(timeout): returns as soon as the content is
    there, and only waits the full `timeout` if it never appears (in which case
    we carry on with whatever rendered, exactly as the old sleep did).
    """
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.common.exceptions import TimeoutException

    try:
        WebDriverWait(driver, timeout).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
            and len(d.find_elements(By.CSS_SELECTOR, css)) >= min_count
        )
    except TimeoutException:
        logger.debug(f"  Timed out after {timeout}s waiting for '{css}' x{min_count}")


def _discard_driver(driver):
    """Kill a driver and drop it from the pool — used when it's found dead."""
    _thread_local.driver = None
    try:
        driver.quit()
    except Exception:
        pass
    with _driver_registry_lock:
        if driver in _driver_registry:
            _driver_registry.remove(driver)


def get_driver(headless: bool = True):
    """
    Return this thread's pooled WebDriver, launching one on first use and
    reusing it for every subsequent call on the same thread. Chrome startup
    costs seconds; a scan touches 90+ sites across a handful of worker
    threads, so one browser per thread instead of one per site saves most
    of that cost.

    Selenium sessions aren't safe to share across threads, so the pool is
    strictly per-thread (via threading.local) — nothing here needs locking
    except the registry used to close every driver at the end of a run.
    """
    driver = getattr(_thread_local, "driver", None)
    if driver is not None:
        try:
            _ = driver.current_url  # cheap liveness check — raises if the session died
            return driver
        except Exception:
            _discard_driver(driver)

    driver = _launch_driver(headless)
    _thread_local.driver = driver
    with _driver_registry_lock:
        _driver_registry.append(driver)
    return driver


def quit_all_drivers():
    """Close every pooled driver. Call once the parallel scraping phase is done."""
    with _driver_registry_lock:
        drivers, _driver_registry[:] = list(_driver_registry), []
    for driver in drivers:
        try:
            driver.quit()
        except Exception:
            pass


# Each run is its own `python job_scraper.py` process, so a plain atexit hook
# is enough to catch drivers left behind by a crash mid-scan — no need to
# thread a try/finally through run_scraper() for the same guarantee.
atexit.register(quit_all_drivers)
