"""
Kernel Module - Core OS functionality
Manages processes, memory, and system resources
"""

import threading
import time
import uuid
from typing import Dict, List, Optional
from dataclasses import dataclass, field
from enum import Enum


class ProcessState(Enum):
    """Process states"""
    NEW = "new"
    READY = "ready"
    RUNNING = "running"
    WAITING = "waiting"
    TERMINATED = "terminated"


@dataclass
class Process:
    """Represents a process in the system"""
    pid: str
    name: str
    state: ProcessState = ProcessState.NEW
    priority: int = 0
    memory: int = 0
    created_at: float = field(default_factory=time.time)
    ai_assisted: bool = False
    
    def __post_init__(self):
        if not self.pid:
            self.pid = str(uuid.uuid4())[:8]


class Kernel:
    """Core kernel that manages system resources"""
    
    def __init__(self):
        self.processes: Dict[str, Process] = {}
        self.memory_total = 1024  # MB
        self.memory_used = 0
        self.running = False
        # Guards processes and memory_used together: the capacity check and
        # the allocation must be one step, or concurrent callers can each pass
        # the check and overcommit memory.
        self._lock = threading.RLock()
        
    def boot(self):
        """Boot the kernel"""
        self.running = True
        print("Pandora AIOS Kernel v0.1.0 booting...")
        print(f"Total Memory: {self.memory_total}MB")
        
    def shutdown(self):
        """Shutdown the kernel"""
        print("Shutting down Pandora AIOS...")
        with self._lock:
            for pid in list(self.processes.keys()):
                self.kill_process(pid)
            self.running = False
        
    def create_process(self, name: str, memory: int = 10, 
                      priority: int = 0, ai_assisted: bool = False) -> Process:
        """Create a new process.

        Raises TypeError for a non-integer ``memory`` (bool included), ValueError
        for a non-positive one, and MemoryError when it does not fit in the free
        memory. Validation runs before any accounting, so a rejected request
        leaves ``memory_used`` untouched.
        """
        if isinstance(memory, bool) or not isinstance(memory, int):
            raise TypeError(f"memory must be an int, got {type(memory).__name__}")
        if memory < 1:
            raise ValueError(f"memory must be at least 1MB, got {memory}")
        with self._lock:
            if self.memory_used + memory > self.memory_total:
                raise MemoryError("Not enough memory to create process")

            process = Process(
                pid=self._new_pid(),
                name=name,
                memory=memory,
                priority=priority,
                ai_assisted=ai_assisted,
                state=ProcessState.READY
            )

            self.processes[process.pid] = process
            self.memory_used += memory
            return process

    def _new_pid(self) -> str:
        """Return a PID not already in use (caller holds the lock).

        PIDs are 8 hex characters, so collisions are possible; reusing one
        would overwrite a live process while still charging its memory, which
        then could never be freed.
        """
        while True:
            pid = str(uuid.uuid4())[:8]
            if pid not in self.processes:
                return pid
        
    def kill_process(self, pid: str) -> bool:
        """Terminate a process"""
        with self._lock:
            process = self.processes.pop(pid, None)
            if process is None:
                return False
            process.state = ProcessState.TERMINATED
            self.memory_used -= process.memory
            return True
        
    def list_processes(self) -> List[Process]:
        """List all processes"""
        with self._lock:
            return list(self.processes.values())
        
    def get_process(self, pid: str) -> Optional[Process]:
        """Get a process by PID"""
        return self.processes.get(pid)
        
    def get_memory_info(self) -> Dict[str, int]:
        """Get memory information"""
        with self._lock:
            return {
                "total": self.memory_total,
                "used": self.memory_used,
                "free": self.memory_total - self.memory_used
            }
