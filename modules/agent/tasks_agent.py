import datetime
import threading

from .shared import number, run_every, stream_cmd


class TasksMixin:
    def init_tasks(self):
        self._tasks_cfg = [t for t in self.config.get("tasks") or []
                           if isinstance(t, dict) and str(t.get("cmd") or "").strip()]

    def _run_task(self, cmd, write_to_terminal=True):
        with self.busy(f"task: {cmd}"):
            if write_to_terminal:
                self.run_to_terminal(cmd)
            else:
                stream_cmd(cmd)

    def _log_task(self, cmd, log_on_run=True):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        msg = f'{ts}: Task "{cmd}" started!'
        if log_on_run and self._terminal_output_enabled():
            self.publish(self.terminal_output_topic, msg)
        if self.tty_output:
            print(self._gray(msg))
        if self.log_file is not None:
            try:
                full_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.log_file.write(f"[{full_ts}] {msg}\n")
                self.log_file.flush()
            except Exception:
                pass

    def tasks_loop(self):
        run_every(self._stop_event, [
            (number(task.get("update_interval"), 3600), self._task_starter(task)) for task in self._tasks_cfg
        ])

    def _task_starter(self, task):
        cmd = str(task["cmd"]).strip()
        running = []

        def start():
            if running and running[0].is_alive():
                return
            self._log_task(cmd, bool(task.get("log_on_run", True)))
            running[:] = [threading.Thread(
                target=self._run_task, args=(cmd, bool(task.get("write_to_terminal", True))), daemon=True)]
            running[0].start()
        return start
