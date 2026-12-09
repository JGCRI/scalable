
import abc
import asyncio
import copy
import os
import re
import shlex
import sys
import tempfile
from contextlib import suppress
from typing import Any

from distributed.core import Status
from distributed.deploy.spec import ProcessInterface, SpecCluster
from distributed.scheduler import Scheduler
from distributed.security import Security
from distributed.utils import NoOpAwaitable

from .common import logger
from .support import *  # noqa: F401,F403 - re-exported for legacy users
from .utilities import *  # noqa: F401,F403 - re-exported for legacy users

DEFAULT_WORKER_COMMAND = "distributed.cli.dask_worker"
WORKER_LAUNCH_THRESHOLD_MINS = 2

job_parameters = """ 
""".strip()


cluster_parameters = """
    account : str
        Accounting string associated with each worker job. 
    comm_port : int
        The network port on which the cluster can contact the host 
    config_path : str
        The legacy config_dict is loaded from this YAML file (when it exists)
        and every update is written back to it. 
        Defaults to None.
    discover_dockerfile : bool
        Legacy behaviour, seeds the config_dict with info from a Dockerfile.
        Defaults to False
    logs_location : str
        The location to store worker logs. Default to the logs folder in the 
        current directory.
    suppress_logs : bool
        Whether or not to suppress logs. Defaults to False.
    name : str
        The name of the cluster, which would also be used to name workers. 
        Defaults to class name. 
    queue : str
        Destination queue for each worker job. 
    run_scripts_path : str
        The path where the run scripts are located. Defaults to ./run_scripts.
        The run scripts should be in the format <worker tag>_script.sh.
    security : Security
        A security object containing the TLS configuration for the worker. If 
        True then a temporary security object with a self signed certificate 
        is created.
    use_run_scripts : bool
        Whether or not to use the run scripts. Defaults to True.
    walltime : str
        Walltime for each worker job.
""".strip()


class Job(ProcessInterface, abc.ABC):
    """Base class to launch Dask workers on Job queues

    This class should not be used directly, use a class appropriate for
    your queueing system (e.g. PBScluster or SLURMCluster) instead.

    Parameters
    ----------
    {job_parameters}

    Attributes
    ----------
    cancel_command: str
        Abstract attribute for job scheduler cancel command,
        should be overridden

    Methods
    -------
    close()
        Close the current worker

    See Also
    --------
    SLURMCluster
    """.format(job_parameters=job_parameters)

    # Following class attributes should be overridden by extending classes if necessary.
    cancel_command = None
    job_id_regexp = r"(?P<job_id>\d+)"

    @abc.abstractmethod
    def __init__(
        self,
        scheduler=None,
        name=None,
        cpus=None,
        memory=None,
        nanny=True,
        protocol=None,
        security=None,
        interface=None,
        death_timeout=None,
        local_directory=None,
        worker_command=DEFAULT_WORKER_COMMAND,
        worker_extra_args=None,
        python=sys.executable,
        comm_port=None,
        hardware=None,
        tag=None,
        container=None,
        launched=None,
        removed=None,
        shared_lock=None,
        use_run_scripts=True,
        run_scripts_path=None,
        preload_script=None,
    ) -> None:
        """
        Parameters
        ----------
        {job_parameters}
        """.format(job_parameters=job_parameters)
        
        if container is None:
            raise ValueError(
                "Container cannot be None. The information about launching the worker "
                "is located inside the container object."
            )
        
        if launched is None:
            raise ValueError(
                "Launched list is None. Every worker needs a launched list for the cluster "
                "to be able to monitor the workers effectively. Please try again."
            )
        
        if removed is None:
            raise ValueError(
                "Removed dictionary is None. Every worker needs a removed dictionary for the cluster "
                "to be able to monitor the workers effectively. Please try again."
            )

        if tag is None:
            raise ValueError(
                "Each worker is required to have a tag. Please try again."
            )
        
        if hardware is None:
            raise ValueError(
                "No hardware resources object. Please try again."
            )
        
        if comm_port is None:
            raise ValueError(
                "Communicator port not given. You must specify the communicator port "
                "for the workers to be launched. Please try again"
            )
        
        self.tag = tag
        
        if run_scripts_path is None:
            run_scripts_path = "./run_scripts"
        
        if use_run_scripts:
            if not os.path.exists(run_scripts_path):
                raise ValueError(
                    f"The run scripts path is invalid. The directory {run_scripts_path} does "
                    "not exist. Please try again."
                )
            if not os.path.isfile(f"{run_scripts_path}/{self.tag}_script.sh"):
                raise ValueError(
                    f"The run script for the tag {self.tag} does not exist. Please try again."
                    "The run script should be named <worker tag>_script.sh and should be located "
                    "at run_scripts_path."
                )
                    
        if shared_lock is None:
            logger.warning("No shared async lock provided. This could lead to race conditions.")

        # Always work on a fresh list so default-arg mutation cannot leak
        # between Job instances (the historic ``worker_extra_args=[]`` default
        # made every Job share the same list).
        worker_extra_args = list(worker_extra_args) if worker_extra_args else []

        if security:
            worker_security_dict = security.get_tls_config_for_role("worker")
            security_command_line_list = [
                ["--tls-" + key.replace("_", "-"), value]
                for key, value in worker_security_dict.items()
                # 'ciphers' parameter does not have a command-line equivalent
                if key != "ciphers"
            ]
            security_command_line = sum(security_command_line_list, [])
            worker_extra_args = worker_extra_args + security_command_line

        self.comm_port = comm_port
        self.launched = launched
        self.removed = removed
        self.container = container
        self.scheduler = scheduler
        self.hardware = hardware
        self.name = name
        self.shared_lock = shared_lock
        self.use_run_scripts = use_run_scripts
        self.job_id = None        

        super().__init__()

        container_info = self.container.get_info_dict()
        
        if cpus is None:
            cpus = container_info['CPUs']
        if memory is None:
            memory = container_info['Memory']
        if preload_script is None:
            preload_script = container_info['PreloadScript']
        self.cpus = cpus
        self.memory = memory
        processes = 1        

        if interface and "--interface" not in worker_extra_args:
            worker_extra_args.extend(["--interface", interface])
        if protocol and "--protocol" not in worker_extra_args:
            worker_extra_args.extend(["--protocol", protocol])

        # ``self.memory`` is an integer in GB after the Container fix; it can
        # also legally be ``None`` (no explicit limit). Compose the memory
        # argument as a single string so we don't depend on parse_bytes
        # accepting non-string input.
        self.worker_memory = self.memory  # GB
        memory_arg = (
            f"{self.worker_memory}GB" if self.worker_memory is not None else "auto"
        )

        # dask-worker command line build
        run_script = (
            f"{run_scripts_path}/{self.tag}_script.sh" if use_run_scripts else ""
        )
        dask_worker_command = f"{run_script} python3 -m {worker_command}"

        command_args = [dask_worker_command, self.scheduler]

        # common — every value is coerced to ``str`` so the resulting argv is
        # uniform and survives the communicator's text-only transport.
        command_args.extend(["--name", str(self.name)])
        command_args.extend(["--nthreads", "1"])
        command_args.extend(["--memory-limit", memory_arg])

        # distributed.cli.dask_worker specific
        if worker_command == "distributed.cli.dask_worker":
            command_args.extend(["--nworkers", str(processes)])
            command_args.append("--nanny" if nanny else "--no-nanny")

        if death_timeout is not None:
            command_args.extend(["--death-timeout", str(death_timeout)])
        if local_directory is not None:
            command_args.extend(["--local-directory", str(local_directory)])
        if tag is not None:
            command_args.extend(["--resources", f"'{tag}'=1"])
        if preload_script is not None:
            command_args.extend(["--preload", f"'{preload_script}'"])
        if worker_extra_args:
            command_args.extend(worker_extra_args)

        self.command_args = command_args

        self._command_template = " ".join(map(str, command_args))
    
    async def _run_command(self, command: list[str]) -> str:
        out = await self._call(command, self.comm_port)
        return out

    def _job_id_from_submit_output(self, out: str) -> str:
        match = re.search(self.job_id_regexp, out)
        if match is None:
            msg = (
                "Could not parse job id from submission command "
                "output.\nJob id regexp is {!r}\nSubmission command "
                "output is:\n{}".format(self.job_id_regexp, out)
            )
            raise ValueError(msg)

        job_id = match.groupdict().get("job_id")
        if job_id is None:
            msg = (
                "You need to use a 'job_id' named group in your regexp, e.g. "
                "r'(?P<job_id>\\d+)'. Your regexp was: "
                "{!r}".format(self.job_id_regexp)
            )
            raise ValueError(msg)

        return job_id

    async def close(self) -> None:
        """Close the current worker. """
        logger.debug("Stopping worker: %s job: %s", self.name, self.job_id)
        await self._close_job(self.job_id, self.cancel_command, self.comm_port)

    async def check_launched_worker(self) -> None:
        """Verify the worker registered with the scheduler within the threshold.

        Notes
        -----
        Reaches into Dask's private ``scheduler._worker_collections`` because
        there is currently no public hook. The access is guarded so that
        upstream Dask refactors degrade to "not closing" rather than crashing
        the watchdog.
        """
        await asyncio.sleep(WORKER_LAUNCH_THRESHOLD_MINS * 60)
        try:
            collections = getattr(
                self._cluster().scheduler, "_worker_collections", None
            )
            if collections is None:
                logger.debug(
                    "Scheduler does not expose _worker_collections; skipping "
                    "launch verification for %s",
                    self.name,
                )
                return
            latest = collections[-1] if collections else {}
            registered = self.name in latest
        except Exception:  # pragma: no cover - defensive
            logger.exception("Failed to verify worker launch for %s", self.name)
            return
        if not registered:
            logger.error(
                "Worker %s did not launch successfully within %d min. Closing job...",
                self.name,
                WORKER_LAUNCH_THRESHOLD_MINS,
            )
            await self.close()

    @classmethod
    async def _close_job(cls, job_id: str, cancel_command: str, port: int) -> None:
        with suppress(RuntimeError):  # deleting job when job already gone
            await cls._call(shlex.split(cancel_command) + [job_id], port)
        logger.debug("Closed job %s", job_id)

    @staticmethod
    async def _call(cmd: list[str], port: int) -> str:
        """Call a command using asyncio.create_subprocess_exec.

        This centralizes calls out to the command line, providing consistent
        outputs, logging, and an opportunity to go asynchronous in the future.

        Parameters
        ----------
        cmd: List(str)
            A command, each of which is a list of strings to hand to
            asyncio.create_subprocess_exec
        port: int
            A port number between 0-65535 signifying the port that the 
            communicator program is running on the host

        Examples
        --------
        >>> self._call(['ls', '/foo'], 1919)

        Returns
        -------
        str
            The stdout produced by the command, as string.

        Raises
        ------
        RuntimeError if the command exits with a non-zero exit code
        """
        cmd = list(map(str, cmd))
        cmd += "\n"
        cmd_str = " ".join(cmd)
        logger.info(
            "Executing the following command to command line\n{}".format(cmd_str)
        )
        

        proc = await get_cmd_comm(port=port)
        if proc.returncode is not None:
            raise RuntimeError(
                "Communicator exited prematurely.\n"
                "Exit code: {}\n"
                "Command:\n{}\n"
                "stdout:\n{}\n"
                "stderr:\n{}\n".format(proc.returncode, cmd_str, proc.stdout, proc.stderr)
            )
        send = bytes(cmd_str, encoding='utf-8')
        out, _ = await proc.communicate(input=send)
        await proc.wait()
        out = out.decode()
        out = out.strip()
        return out


class JobQueueCluster(SpecCluster):
    __doc__ = """
    Deploy Dask on a Job queuing system

    This is a superclass, and is rarely used directly.  It is more common to
    use an object like SLURMCluster others.

    However, it can be used directly if you have a custom ``Job`` type.
    This class relies heavily on being passed a ``Job`` type that is able to
    launch one Job on a job queueing system.

    Parameters
    ----------
    job_cls : Job
        A class that can be awaited to ask for a single Job
    {cluster_parameters}
    """.format(
        cluster_parameters=cluster_parameters
    )

    def __init__(
        self,
        job_cls: Job = None,
        # Cluster keywords
        loop=None,
        security=None,
        shared_temp_directory=None,
        silence_logs="error",
        name=None,
        asynchronous=False,
        # Scheduler-only keywords
        dashboard_address=None,
        host=None,
        scheduler_options=None,
        scheduler_cls=Scheduler,  # Use local scheduler for now
        # Options for both scheduler and workers
        interface=None,
        protocol=None,
        # Optional per-role overrides; each falls back to ``interface``
        scheduler_interface=None,
        worker_interface=None,
        # Custom keywords
        comm_port=None,
        logs_location=None,
        suppress_logs=False,
        config_path=None,
        discover_dockerfile=False,
        **job_kwargs
    ) -> None:
        
        if comm_port is None:
            comm_port = os.getenv("COMM_PORT", None)
        if comm_port is None:
            raise ValueError(
                "Communicator port not given. You must specify the communicator port "
                "for the workers to be launched. Please try again"
            )

        if job_cls is not None:
            self.job_cls = job_cls

        if self.job_cls is None:
            raise ValueError(
                "You need to specify a Job type. Two cases:\n"
                "- you are inheriting from JobQueueCluster (most likely): you need to add a 'job_cls' class variable "
                "in your JobQueueCluster-derived class {}\n"
                "- you are using JobQueueCluster directly (less likely, only useful for tests): "
                "please explicitly pass a Job type through the 'job_cls' parameter.".format(
                    type(self)
                )
            )
        
        if interface is None:
            interface = "ib0"

        scheduler_interface = scheduler_interface or interface
        worker_interface = worker_interface or interface

        if dashboard_address is not None:
            raise ValueError(
                "Please pass 'dashboard_address' through 'scheduler_options': use\n"
                'cluster = {0}(..., scheduler_options={{"dashboard_address": ":12345"}}) rather than\n'
                'cluster = {0}(..., dashboard_address="12435")'.format(
                    self.__class__.__name__
                )
            )

        if host is not None:
            raise ValueError(
                "Please pass 'host' through 'scheduler_options': use\n"
                'cluster = {0}(..., scheduler_options={{"host": "your-host"}}) rather than\n'
                'cluster = {0}(..., host="your-host")'.format(self.__class__.__name__)
            )

        if protocol is None and security is not None:
            protocol = "tls://"

        if security is True:
            try:
                security = Security.temporary()
            except ImportError as exc:
                raise ImportError(
                    "In order to use TLS without pregenerated certificates "
                    "`cryptography` is required, please install it using "
                    "either pip or conda"
                ) from exc
        
        self.comm_port = comm_port
        self.hardware = HardwareResources()
        self.shared_lock = asyncio.Lock()
        self.launched = []
        self.removed = {}
        self.status = Status.created
        self.specifications = {}
        self.model_configs = ModelConfig(path=config_path, discover_dockerfile=discover_dockerfile)
        self.exited = False
        self.active_job_ids = []

        default_scheduler_options = {
            "protocol": protocol,
            "dashboard_address": os.getenv("DASH_PORT", "8787"),
            "security": security,
        }

        # scheduler_options overrides parameters common to both workers and
        # scheduler. Default to {} if the caller passed None (which is the
        # safe replacement for the previous mutable-default ``={}``).
        scheduler_options = dict(default_scheduler_options, **(scheduler_options or {}))

        # Use the same network interface as the workers if scheduler ip has not
        # been set through scheduler_options via 'host' or 'interface'
        if "host" not in scheduler_options and "interface" not in scheduler_options:
            scheduler_options["interface"] = scheduler_interface

        scheduler = {
            "cls": scheduler_cls,
            "options": scheduler_options,
        }
        
        if not suppress_logs:
            if logs_location is None:
                directory_name = self.job_cls.__name__.replace("Job", "") + "Cluster"
                logs_location = create_logs_folder("logs", directory_name)
            self.logs_location = logs_location
        else:
            self.logs_location = None

        self.shared_temp_directory = shared_temp_directory
        
        job_kwargs["interface"] = worker_interface
        job_kwargs["protocol"] = protocol
        job_kwargs["security"] = self._get_worker_security(security)
        job_kwargs["comm_port"] = self.comm_port
        job_kwargs["hardware"] = self.hardware
        job_kwargs["shared_lock"] = self.shared_lock
        job_kwargs["logs_location"] = self.logs_location
        job_kwargs["launched"] = self.launched
        job_kwargs["removed"] = self.removed
        job_kwargs["active_job_ids"] = self.active_job_ids
        self._job_kwargs = job_kwargs

        worker = {"cls": self.job_cls, "options": self._job_kwargs}

        self.containers = {}

        super().__init__(
            scheduler=scheduler,
            worker=worker,
            security=security,
            loop=loop,
            silence_logs=silence_logs,
            asynchronous=asynchronous,
            name=name,
        )

    def add_workers(self, tag: str | None = None, n: int = 0) -> Any:
        """Add workers to the cluster.  

        Parameters
        ----------
        tag: str
            The tag or the container type of the worker to be launched 
            usually associated with the programs stored in the container.
            Examples could include "gcam" for the gcam container and 
            "stitches" for the stitches container.
        n: int
            The number of workers desired to be launched with the given tag. 

        Examples
        --------
        >>> cluster.add_workers("gcam", 4)
        
        """
        if self.exited or self.status in (Status.closing, Status.closed):
            return
        if tag is not None and tag not in self.containers:
            logger.error(f"The tag ({tag}) given is not a recognized tag for any of the containers. "
                        "Please add a container with this tag to the cluster by using "
                        "add_container() and try again.")
            return
        # NOTE: worker_spec is a DASK internal dict which is manipulated to 
        # add "custom" workers to the cluster. This dict is in the form:
        # {worker_name: worker_spec}
        # where worker_name is the name of the worker and worker_spec is a
        # dictionary containing the worker specifications.

        # With "vanilla" Dask, the worker_spec dict for all the worker_names 
        # is the same or similar. However, in this case, the worker_spec is 
        # customized for each worker enabling hetereogeneous clusters.
        tags = [tag for _ in range(n)]
        for key, value in self.workers.items():
            # Remove workers that are closing or closed
            if value.status in (Status.closing, Status.closed, Status.closing_gracefully):
                del self.worker_spec[key]
        for tag in tags:
            # If the tag is in the removed dictionary with a positive value, it 
            # means that workers with this tag are slated for removal. So, 
            # the add operation is skipped for as many as to be removed.
            if tag in self.removed:
                if self.removed[tag] > 0:
                    self.removed[tag] -= 1
                    continue
            # Get a new worker specification depending on the tag.
            new_worker = self.new_worker_spec(tag)
            # Update the worker_spec dictionary with the new worker spec.
            self.worker_spec.update(dict(new_worker))
        # "Correct state" of the cluster so that the new worker is recognized 
        # and launched by the scheduler.
        self.loop.add_callback(self._correct_state)
        if self.asynchronous:
            return NoOpAwaitable() 
        
    def remove_workers(self, tag: str | None = None, n: int = 0) -> Any:
        """Remove workers from the cluster.

        Parameters
        ----------
        tag: str
            The tag or the container type of the worker to be removed. 
            Examples could include "gcam" for the gcam container and 
            "stitches" for the stitches container.
        n: int
            The number of workers desired to be removed with the given tag.

        Examples
        --------
        >>> cluster.remove_workers("gcam", 4)
        
        """
        if self.exited:
            return
        if tag is not None and tag not in self.containers:
            logger.error(f"The tag ({tag}) given is not a recognized tag for any of the containers. "
                        "Please add a container with this tag to the cluster by using "
                        "add_container() and try again.")
            return
        # Get list of idle workers with the given tag.
        can_remove = [worker.name for worker in self.scheduler.idle.values() if tag in worker.name]
        # If the number of workers to be removed is greater than the number of
        # idle workers, then add the number of needed workers regardless of 
        # their status.
        if n > len(can_remove):
            can_remove.extend([worker_name for worker_name in list(self.worker_spec.keys()) if tag in worker_name])
            can_remove = list(set(can_remove))
        current = len(can_remove)
        if n > current:
            logger.warning(f"Cannot remove {n} workers. Only {current} workers found, removing all.")
            n = current
        can_remove = can_remove[:n]
        if n != 0 and self.status not in (Status.closing, Status.closed):
            if tag not in self.removed:
                self.removed[tag] = 0
            # Add the number of workers to be removed to the removed dictionary. 
            # This is done to ensure any related objects are removed and 
            # bookkeeping is maintained. See add_workers() and SlurmJob.close().
            self.removed[tag] += n
            # Retire the workers from the scheduler. 
            self.loop.spawn_callback(self.scheduler.retire_workers, names=can_remove)
            # Delete the worker specs from the worker_spec dictionary.
            for i in range(n):
                del self.worker_spec[can_remove[i]]
            # "Correct state" of the cluster so that the objects are related 
            # data can be removed (internally calls SlurmJob.close()).
            self.loop.add_callback(self._correct_state)
        if self.asynchronous:
            return NoOpAwaitable()

    def add_container(
        self,
        tag: str,
        dirs: dict[str, str],
        path: str | None = None,
        cpus: int = 1,
        memory: str | None = None,
        preload_script: str | None = None,
    ) -> None:
        """Add containers to enable them launching as workers. 
        
        The required dependencies for the workers are assumed to be in the 
        container at the given (or stored) path. The informaton given about the 
        container will be written to the config_dict. 

        Parameters
        ----------
        tag : str
            The tag or the container type of the worker to be launched. 
            Example could include "gcam" for the gcam container and "stitches" 
            for the stitches container.
        dirs : dict
            A dictionary of path-on-worker:path-on-host pairs where 
            path-on-worker is a path mounted to path-on-host. When the worker
            tries to access path-on-worker, it essentially accesssing 
            path-on-work. List of volume/bind mounts. '/tmp' is mounted to the 
            same path on the host by default.
        path : str
            The path at which the container is located at
        cpus : int
            The number of cpus/processor cores to be reserved for this 
            container. Note that this should be 1 if the container is only 
            going to run single-threaded functions or programs. Set it to more 
            than 1 only if the container will run multi-threaded functions. 
            It needs to be ensured by the user that the function uses multiple 
            threads, even if it's launching an external program.
        memory : str
            The amount of memory to be reserved for this container
        preload_script : str
            The path to a script that will be run by each worker before it 
            launches.
        """
        tag = tag.lower()
        self.model_configs.update_dict(tag, 'Dirs', dirs)
        if path:
            self.model_configs.update_dict(tag, 'Path', path)
        self.model_configs.update_dict(tag, 'CPUs', cpus)
        self.model_configs.update_dict(tag, 'PreloadScript', preload_script)
        if memory:
            self.model_configs.update_dict(tag, 'Memory', memory)
        self.containers[tag] = Container(name=tag, spec_dict=self.model_configs.config_dict[tag])

    def _new_worker_name(self, worker_number: int) -> str:
        """Returns new worker name.

        Base worker name on cluster name. This makes it easier to use job
        arrays within Dask-Jobqueue.

        Parameters
        ----------
        worker_number : int
           Worker number
        
        Returns
        -------
        str
           New worker name
        """
        return "{cluster_name}-{worker_number}".format(
            cluster_name=self._name, worker_number=worker_number
        )
    
    def new_worker_spec(self, tag: str) -> dict[str, dict[str, Any]]:
        """Return name and spec for the next worker

        Parameters
        ----------
        tag : str
           tag for the workers

        Returns
        -------
        dict
            Dictionary containing the name and spec for the next worker
        """
        if tag not in self.specifications:
            self.specifications[tag] = copy.copy(self.new_spec)
            if tag not in self.containers:
                raise ValueError(f"The tag ({tag}) given is not a recognized tag for any of the containers."
                                "Please add a container with this tag to the cluster by using"
                                "add_container() and try again. User error at this point shouldn't happen."
                                "Likely a bug.")
            # Different spec is returned based on the tag
            self.specifications[tag]["options"] = copy.copy(self.new_spec["options"])
            self.specifications[tag]["options"]["container"] = self.containers[tag]
            self.specifications[tag]["options"]["tag"] = tag
        self._i += 1
        new_worker_name = f"{self._new_worker_name(self._i)}-{tag}"
        while new_worker_name in self.worker_spec:
            self._i += 1
            new_worker_name = f"{self._new_worker_name(self._i)}-{tag}"

        return {new_worker_name: self.specifications[tag]}
    
    def _get_worker_security(self, security: Any) -> Any:
        """Dump temporary parts of the security object into a 
        shared_temp_directory.
        """
        if security is None:
            return None

        worker_security_dict = security.get_tls_config_for_role("worker")

        # dumping of certificates only needed if multiline in-memory keys are contained
        if not any(
            [
                (value is not None and "\n" in value)
                for value in worker_security_dict.values()
            ]
        ):
            return security
        # a shared temp directory should be configured correctly
        elif self.shared_temp_directory is None:
            shared_temp_directory = os.getcwd()
            logger.warning(
                "Using a temporary security object without explicitly setting a shared_temp_directory: " 
                "writing temp files to current working directory ({}) instead. You can set this value by "
                "using dask for e.g. `dask.config.set({{'jobqueue.pbs.shared_temp_directory': '~'}})` "
                "or by setting this value in the config file found in `~/.config/dask/jobqueue.yaml` ".format(
                    shared_temp_directory
                ),
                category=UserWarning,
            )
        else:
            shared_temp_directory = os.path.expanduser(
                os.path.expandvars(self.shared_temp_directory)
            )

        security = copy.copy(security)

        for key, value in worker_security_dict.items():
            # dump worker in-memory keys for use in job_script
            if value is not None and "\n" in value:
                try:
                    f = tempfile.NamedTemporaryFile(
                        mode="wt",
                        prefix=".dask-jobqueue.worker." + key + ".",
                        dir=shared_temp_directory,
                    )
                except OSError as e:
                    raise OSError(
                        'failed to dump security objects into shared_temp_directory({})"'.format(
                            shared_temp_directory
                        )
                    ) from e

                # make sure that the file is bound to life time of self by keeping a reference to the file handle
                setattr(self, "_job_" + key, f)
                f.write(value)
                f.flush()
                # allow expanding of vars and user paths in remote script
                if self.shared_temp_directory is not None:
                    fname = os.path.join(
                        self.shared_temp_directory, os.path.basename(f.name)
                    )
                else:
                    fname = f.name
                setattr(
                    security,
                    "tls_" + ("worker_" if key != "ca_file" else "") + key,
                    fname,
                )

        return security

    def scale(
        self,
        n: int | None = None,
        jobs: int = 0,
        memory: str | None = None,
        cores: int | None = None,
    ) -> Any:
        """Scale cluster to specified configurations.

        Parameters
        ----------
        n : int
            Target number of workers. ``None`` is treated as "no change".
        jobs : int
            Target number of jobs.
        memory : str
            Target amount of memory.
        cores : int
            Target number of cores.

        Notes
        -----
        Historically this method emitted a warning every time it was called
        and silently flipped the ``self.exited`` flag whenever ``n`` was 0 or
        ``None``, which violated the
        :class:`distributed.deploy.SpecCluster` contract: a Dask consumer
        calling ``cluster.scale(0)`` would accidentally shut the cluster
        down. The new behaviour forwards arguments to
        :meth:`SpecCluster.scale` without side effects on ``self.exited``.

        To explicitly tear the cluster down, call :meth:`shutdown` (or
        :meth:`close`) instead.
        """
        return super().scale(n=( jobs if n is None else n), memory=memory, cores=cores)

    def shutdown(self) -> Any:
        """Mark the cluster as exiting and scale workers to zero.

        This is the explicit, non-deprecated replacement for the previous
        side-effect of calling ``scale(0)``. Typically followed by a
        :meth:`close` call.
        """
        logger.info("shutdown() requested; scaling cluster to zero workers")
        self.exited = True
        return super().scale(0)
    
    
