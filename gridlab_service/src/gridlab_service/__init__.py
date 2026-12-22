"""
Services with a lifecycle, each on its own thread, and a watchdog that stops them all.

A service is a subclass of `BaseService` with three hooks: `_initialize` (set up
the device or the connection), `_run` (one cycle of work, called periodically) and
`_cleanup` (bring the device to a safe state). Its status follows `ServiceStatus`:
initialize, run, then stop, either on request or after an error. An exception
raised by `_run` puts the service in error and runs its `_cleanup`.

`ServiceManager.run_loop_with_watchdog` blocks the main thread until Ctrl+C or
until one service is in error, then stops the services in the order given.

    from gridlab_service import BaseService, ServiceManager, loguru_standard_config

    class Meter(BaseService):
        def __init__(self, name):
            super().__init__(name)
            self.run_each(seconds=1)
            self.DATA['power_kW'] = None        # shared with the other services

        def _initialize(self): ...              # open the connection
        def _run(self): ...                     # read, store in self.DATA
        def _cleanup(self): ...                 # close the connection

    loguru_standard_config()
    meter = Meter("meter")
    meter.initialize()
    meter.start()
    ServiceManager.run_loop_with_watchdog([meter])
"""

from __future__ import annotations

import datetime
import logging
import sys
import threading
import time
from abc import ABC, abstractmethod
from enum import IntEnum
from threading import Event, Lock, Thread

from loguru import logger

__all__ = ["BaseService", "ServiceManager", "ServiceStatus", "loguru_standard_config"]


def loguru_standard_config(level: str = "INFO"):
    # Route uncaught exceptions through Loguru
    def exception_handler(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        logger.opt(exception=(exc_type, exc_value, exc_traceback)).error("Uncaught exception")

    # Optional: intercept stdlib logging so it doesn't add a second console handler elsewhere
    class InterceptHandler(logging.Handler):
        def emit(self, record):
            try:
                lvl = logger.level(record.levelname).name
            except ValueError:
                lvl = record.levelno
            logger.opt(depth=6, exception=record.exc_info).log(lvl, record.getMessage())

    logging.basicConfig(handlers=[InterceptHandler()], level=0, force=True)

    # Clean slate and set exception hook
    logger.remove()
    sys.excepthook = exception_handler

    # Add exactly ONE colored console sink
    logger.add(
        sys.stderr,
        level=level,
        colorize=True,
        backtrace=True,          # nicer stack traces from the error origin
        diagnose=False,          # set True if you want variable values (very verbose)
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> "
            "| <level>{level: <8}</level> "
            "| <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> "
            "- <level>{message}</level>"
        ),
    )




class ServiceStatus(IntEnum):
    """
    Enum representing the lifecycle status of a service.
    """
    INACTIVE = 0
    INITIALIZING = 1
    INITIALIZED = 2
    RUN_REQUESTED = 3
    RUNNING = 4
    # These states are navigated during the healthy termination stage of the service
    STOP_REQUESTED = 5
    STOPPING = 6
    STOPPED = 10

    # These states are navigated during the unhealthy termination stage of the service
    ERROR = -1  # Any error in the initialization or running phase, will set the service to this state, before evolving to the following
    STOPPING_AFTER_ERROR = -6
    STOPPED_AFTER_ERROR = -10

    

class PeriodicTaskSettings:
    ''' Settings for periodic tasks. '''
    def __init__(self, period_sec: float):
        self.period_sec: float = period_sec
        self.t0: float = 0
        self.iter: int = 0
        self.acc_delay_sec: float = 0.0
    
    def set_t0(self, t0: float):
        if self.t0 != 0:
            raise ValueError("t0 already set")
        self.t0 = t0

    def add_to_delay(self, delay_sec: float):
        self.acc_delay_sec += delay_sec

    def increment_iter(self):
        self.iter += 1

    
class ScheduledTaskSettings:
    ''' Settings for scheduled tasks (hourly/daily/weekly). '''
    def __init__(self, hour: int, minute: int):
        self.hour: int = hour
        self.minute: int = minute

    def set_schedule(self, hour: int, minute: int):
        self.hour = hour
        self.minute = minute


# Maximum sleep time in seconds, to allow interrupting the sleep with a stop request
MAX_SLEEP_TIME = 3

class BaseService(ABC):
    """
    Abstract base class for a state-aware service.
    Provides a structured lifecycle: initialize → start → stop or error.
    Includes background execution on threads and loguru logging.
    """

    def __init__(self, name: str = None):
        """
        Initialize the service with optional name and register the service in the Service manager.
        """
        self._status = ServiceStatus.INACTIVE
        self._lock = Lock()
        self._last_error = None
        self._name = name or self.__class__.__name__
        self._thread: Thread = None
        self._stop_event = Event()
        logger.debug(f"[{self._name}] Created service with status: {self._status.name}")
        # For periodic execution. Configured by dedicated functions (see below)
        self._scheduled_task_settings = None
        self._periodic_task_settings = None
        # Generic data dictionary to store measurements or other information from this service.
        self.DATA: dict[str, float] = dict()
        ServiceManager.register_service(self)


    # --- Configure periodic or scheduled execution
    def run_each(self, seconds: int=0, minutes: int=0, hours: int=0):
        """ Configure the service to run periodically every specified interval. """
        period_sec = seconds + minutes * 60 + hours * 3600
        assert period_sec > 0, "Period must be positive."
        assert self._scheduled_task_settings is None, "Cannot set both periodic and scheduled execution."
        self._periodic_task_settings = PeriodicTaskSettings(period_sec=period_sec)
        

    def run_at_the_clock_mark(self, hour: int=None, minute: int=None):
        """
        Configure the service to run once at the specified hour and minute clock mark.
        If hour is omitted, the service will run at the specified minute of every hour.
        """
        assert minute is not None or hour is not None, "At least one of minute or hour must be specified."
        assert self._periodic_task_settings is None, "Cannot set both periodic and scheduled execution."
        self._scheduled_task_settings = ScheduledTaskSettings(hour=hour, minute=minute)



    @property
    def last_error(self):
        """
        Get the last error encountered by the service.
        """
        return self._last_error
    

    def _set_status(self, status: ServiceStatus, lock: bool = True):
        """
        Set the service status to a new value, optionally acquiring a lock.
        """
        if lock:
            self._lock.acquire()
        logger.debug(f"[{self._name}] Status changing from {self._status.name} to {status.name}")
        self._status = status
        if lock:
            self._lock.release()


    def initialize(self):
        """
        Initialize the service. Raise an exception if initialization fails.
        """
        with self._lock:
            if self._status != ServiceStatus.INACTIVE:
                raise RuntimeError("Service can only be initialized from INACTIVE state.")
            self._set_status(ServiceStatus.INITIALIZING, False)
        try:
            logger.debug(f"[{self._name}] Initializing service.")
            self._initialize()
            self._set_status(ServiceStatus.INITIALIZED)
            logger.debug(f"[{self._name}] Initialization complete.")
        except Exception as e:
            self._last_error = e
            self._set_status(ServiceStatus.ERROR)
            logger.exception(f"[{self._name}] Initialization failed.")
            raise


    @abstractmethod
    def _initialize(self):
        """ Hook for setup logic during initialization. """
        pass

    
    def start(self):
        """
        Start the service in a background thread and return immediately.
        """
        with self._lock:
            if self._status != ServiceStatus.INITIALIZED:
                raise RuntimeError("Service must be INITIALIZED before starting.")
            self._stop_event.clear()
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("Service is already running in a thread.")
            
            # --- Arbitrate among function to run according to configuration
            fnc_to_run = self._run_once
            if self._periodic_task_settings is not None:
                fnc_to_run = self._run_periodically
            if self._scheduled_task_settings is not None:
                fnc_to_run = self._run_scheduled

            # Create and start the thread
            self._thread = Thread(target=fnc_to_run, name=f"{self._name}_Thread")
        
        self._thread.start()
        logger.debug(f"[{self._name}] Service thread started.")



    def _run_once(self):
        """ Thread function. Unhandled exceptions are caught and logged. """
        raise NotImplementedError("Obsolete, use _run, _run_periodically or _run_scheduled instead.")
        try:
            self._set_status(ServiceStatus.RUNNING)
            logger.info(f"[{self._name}] Service is now running.")
            self._run()
            self.cleanup()
            self._set_status(ServiceStatus.STOPPED)
            logger.info(f"[{self._name}] terminated OK after _stop_event.")
        except Exception as e:
            self._last_error = e
            self._set_status(ServiceStatus.ERROR)
            logger.error(f"[{self._name}] Unhandled exception. Terminating.")
            logger.exception(e)
            self.cleanup()
            logger.warning(f"[{self._name}] terminated after error.")
    
    
    
    def _run_periodically(self):
        '''
        Wrapper to run the _run function periodically. Avoid function calling for speed.
        '''
        assert self._periodic_task_settings is not None, "_periodic_task_settings should be configured"
        settings: PeriodicTaskSettings = self._periodic_task_settings

        try:
            self._set_status(ServiceStatus.RUNNING)
            logger.debug(f"[{self._name}] Service is now running.")
            while not self._stop_event.is_set():
                now = time.time()
                if settings.t0 == 0:
                    settings.set_t0(now)
                
                # Exec the function
                self._run()
                exec_time = time.time() - now
                delay = (now - settings.t0) - settings.iter * settings.period_sec
                # PI
                settings.iter += 1
                settings.acc_delay_sec += delay
                pi_p_gain = 0.5
                pi_i_gain = 0.1
                # Sleep time
                sleep_time_sec = settings.period_sec - exec_time - (pi_p_gain * delay + pi_i_gain * settings.acc_delay_sec)

                if sleep_time_sec < 0:
                    logger.warning(f"Service {self._name} running late! exec_time={exec_time:.4f}, delay={delay:.4f}, acc_delay={settings.acc_delay_sec:.4f}, sleep_time={sleep_time_sec:.4f}")
                    sleep_time_sec = 0
                if sleep_time_sec < 0.03:
                    # Sleep time is too small, I will just skip any pause.
                    # Any negative delay caused by not pausing will be compensated at the next cycle.
                    sleep_time_sec = 0
                # Pause
                if sleep_time_sec <= MAX_SLEEP_TIME:
                    time.sleep(sleep_time_sec)
                else:
                    # Break long sleeps into interruptible smaller chunks
                    slept_time = 0
                    while slept_time < sleep_time_sec and not self._stop_event.is_set():
                        short_sleep = min(MAX_SLEEP_TIME, sleep_time_sec - slept_time)
                        time.sleep(short_sleep)
                        slept_time += short_sleep
            self.cleanup(after_error=False)
        except Exception as e:
            """
            All unhandled exceptions in _run's are caught here, causing the service to go into an ERROR state.
            """
            self._last_error = e
            self._set_status(ServiceStatus.ERROR)
            self.cleanup(after_error=True)

            # See whether the following make sense?
            logger.error(f"[{self._name}] Stopping the service after an exception.")
            logger.exception(e)
            self.cleanup(after_error=True)
            logger.warning(f"[{self._name}] terminated after error.")
            


    def _run_scheduled(self):
        raise NotImplementedError("Code to be reviewed.")
        # TODO: review this carefully, especially the part on stopping/error management.

        assert self._scheduled_task_settings is not None, "_scheduled_task_settings should be configured"
        settings: ScheduledTaskSettings = self._scheduled_task_settings
        try:
            self._set_status(ServiceStatus.RUNNING)
            logger.info(f"[{self._name}] Service is now running.")
            while not self._stop_event.is_set():
                now = datetime.datetime.now()
                if ((settings.hour is None or now.hour == settings.hour) and
                    (settings.minute is None or now.minute == settings.minute)):
                    self._run()
                    # Wait until the next minute to avoid multiple executions within the same minute
                    while not self._stop_event.is_set():
                        time.sleep(MAX_SLEEP_TIME)
                        now = datetime.datetime.now()
                        if (settings.minute is not None and now.minute != settings.minute) or \
                           (settings.hour is not None and now.hour != settings.hour):
                            break
                else:
                    time.sleep(MAX_SLEEP_TIME)
            self._cleanup()
            self._set_status(ServiceStatus.STOPPED)
            logger.info(f"[{self._name}] terminated OK after _stop_event.")
        except Exception as e:
            self._last_error = e
            self._set_status(ServiceStatus.ERROR)
            logger.error(f"[{self._name}] Unhandled exception. Terminating.")
            #logger.exception(e)
            self._cleanup()
            logger.warning(f"[{self._name}] terminated after error.")


    @abstractmethod
    def _run(self):
        """ Function to be executed. Exceptions unhandled here will be caught in the _run_x functions above."""
        pass


    def request_stop(self):
        """ Request the service to stop gracefully. """
        if self._status >= ServiceStatus.INACTIVE and self._status <= ServiceStatus.RUNNING:
            # Do not override the service's STATUS if I am past RUNNING.
            self._set_status(ServiceStatus.STOP_REQUESTED)
        self._stop_event.set()

    
    def cleanup(self, after_error: bool = False):
        """ Called upon terminating a service, either after a stop request or an error. """
        try:
            logger.debug(f"[{self._name}] Stopping service (after error={after_error}).")
            if not after_error:
                self._set_status(ServiceStatus.STOPPING)
                self._cleanup()
                self._set_status(ServiceStatus.STOPPED)
            else:
                self._set_status(ServiceStatus.STOPPING_AFTER_ERROR)
                self._cleanup()
                self._set_status(ServiceStatus.STOPPED_AFTER_ERROR)
            logger.debug(f"[{self._name}] Cleanup successful.")
        except Exception as e:
            # This catch any exception raised by _cleanup
            self._last_error = e
            logger.error(f"[{self._name}] Exception during cleanup: {e}")
            logger.error(f"[{self._name}] Cleanup failed.")

    @abstractmethod
    def _cleanup(self):
        """ Hook for logic to execute when service is terminated. """
        pass
    
    
    def join(self):
        """ Join the service thread, blocking until it finishes. """
        self._thread.join()



class ServiceManager:
    """
    Singleton class to manage services.
    """
    _instance = None
    _lock = threading.Lock()

    _services = list()
    _kill_requested = False
    _start_requested = False

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance
    

    @staticmethod
    def register_service(service: BaseService) -> None:
        ''' Register a service to be managed. '''
        ServiceManager._services.append(service)
    


    @staticmethod
    def run_loop_with_watchdog(services_to_halt: list[BaseService] = None, custom_halt_routine: callable = None, run: bool = True) -> None:
        '''
        Run an infinite loop, breakable with a CTRL+C. It monitors all registered services
        and stops all of them if any goes to ERROR state.
        
        services_to_kill: list of services to kill, allowing to specify the order of stopping.
        '''

        if services_to_halt is None:
            services_to_halt = ServiceManager._services


        def halt_services_standard():
            for s in services_to_halt:
                s.request_stop()
                # Wait until the service is stopped (status 10 or -10) before moving on                
                while abs(s._status) != 10:
                    logger.warning(f"Waiting for service {s._name} to stop (current status: {s._status})...")
                    time.sleep(1)

        halt_procedure = halt_services_standard if custom_halt_routine is None else custom_halt_routine

        try:
            while run:
                # Watchdog: detect service in error and stop everything.
                services_in_error = [s for s in ServiceManager._services if s._status <= ServiceStatus.ERROR]
                if len(services_in_error) > 0:
                    # Proceed to an unhealthy termination of the services
                    logger.error("Error detected in one service at least. Stopping all services.")
                    break
                time.sleep(5)
        except KeyboardInterrupt:
            logger.warning("CTRL+C detected. Stopping all services.")
            # That's an healthy termination of all services
        finally:
            halt_procedure()

        # Wait for all services to stop
        time.sleep(1)
        while True:
            if all(abs(s._status) == 10  for s in ServiceManager._services):
                break
            logger.warning("Waiting for all services to stop...")
            time.sleep(2)


        logger.debug("All services have stopped. Goodbye.")
