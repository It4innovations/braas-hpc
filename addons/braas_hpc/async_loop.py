# ##### BEGIN GPL LICENSE BLOCK #####
#
#  This program is free software; you can redistribute it and/or
#  modify it under the terms of the GNU General Public License
#  as published by the Free Software Foundation; either version 2
#  of the License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program; if not, write to the Free Software Foundation,
#  Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301, USA.
#
# ##### END GPL LICENSE BLOCK #####

# (c) Blender Foundation

"""Integration of the asyncio event loop with Blender.

Blender has no asyncio support of its own, so a modal operator
(AsyncLoopModalOperator) periodically "kicks" the event loop from a timer
until all scheduled tasks are done. Operators that need to run coroutines
derive from AsyncModalOperatorMixin and implement async_execute().

Based on the asyncio integration of the Blender Cloud add-on.
"""

import asyncio
import traceback
import concurrent.futures
import logging
import gc
import typing

import bpy

log = logging.getLogger(__name__)

# Keeps track of whether a loop-kicking operator is already running.
_loop_kicking_operator_running = False


def setup_asyncio_executor():
    """Sets up AsyncIO to run properly on each platform."""

    import sys
    import warnings

    # asyncio.get_event_loop() without a current loop emits a DeprecationWarning
    # since Python 3.12 (Blender 5.x ships Python 3.13) and raises RuntimeError
    # since Python 3.14, so only use it to fetch an already existing loop.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None

    if sys.platform == "win32":
        if loop is not None:
            loop.close()
        # On Windows, the default event loop is SelectorEventLoop, which does
        # not support subprocesses. ProactorEventLoop should be used instead.
        # Source: https://docs.python.org/3/library/asyncio-subprocess.html
        loop = asyncio.ProactorEventLoop()
        asyncio.set_event_loop(loop)
    elif loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)


def kick_async_loop(*args) -> bool:
    """Performs a single iteration of the asyncio event loop.

    :return: whether the asyncio loop should stop after this kick.
    """

    loop = asyncio.get_event_loop()

    # Even when we want to stop, we always need to do one more
    # 'kick' to handle task-done callbacks.
    stop_after_this_kick = False

    if loop.is_closed():
        log.warning("loop closed, stopping immediately.")
        return True

    # Passing an explicit loop is required. Without it, the function uses
    # asyncio.get_running_loop(), which raises a RuntimeError as the current
    # loop isn't running.
    all_tasks = asyncio.all_tasks(loop=loop)

    if not len(all_tasks):
        log.debug("no more scheduled tasks, stopping after this kick.")
        stop_after_this_kick = True

    elif all(task.done() for task in all_tasks):
        log.debug(
            "all %i tasks are done, fetching results and stopping after this kick.",
            len(all_tasks),
        )
        stop_after_this_kick = True

        # Clean up circular references between tasks.
        gc.collect()

        for task_idx, task in enumerate(all_tasks):
            if not task.done():
                continue

            # noinspection PyBroadException
            try:
                res = task.result()
                log.debug("   task #%i: result=%r", task_idx, res)
            except asyncio.CancelledError:
                # No problem, we want to stop anyway.
                log.debug("   task #%i: cancelled", task_idx)
            except Exception:
                print("{}: resulted in exception".format(task))
                traceback.print_exc()

    # Run the loop just long enough to process all ready callbacks.
    loop.stop()
    loop.run_forever()

    return stop_after_this_kick


def ensure_async_loop():
    """Start the loop-kicking modal operator (no-op if it is already running)."""
    log.debug("Starting asyncio loop")
    result = bpy.ops.asyncio.loop()
    log.debug("Result of starting modal operator is %r", result)


def erase_async_loop():
    """Stop the asyncio event loop."""
    global _loop_kicking_operator_running

    log.debug("Erasing async loop")

    # Signals AsyncLoopModalOperator.modal() to finish.
    _loop_kicking_operator_running = False

    loop = asyncio.get_event_loop()
    loop.stop()


class AsyncLoopModalOperator(bpy.types.Operator):
    """Modal operator that kicks the asyncio loop from a window-manager timer."""
    bl_idname = "asyncio.loop"
    bl_label = "Runs the asyncio main loop"

    timer = None
    log = logging.getLogger(__name__ + ".AsyncLoopModalOperator")

    def __del__(self):
        global _loop_kicking_operator_running

        # This can be required when the operator is running while Blender
        # (re)loads a file. The operator then doesn't get the chance to
        # finish the async tasks, hence stop_after_this_kick is never True.
        _loop_kicking_operator_running = False

    def execute(self, context):
        context.window_manager.raas_status = "COMMUNICATING"
        context.window_manager.raas_status_txt = ""
        return self.invoke(context, None)

    def invoke(self, context, event):
        # Only one loop-kicking operator may run at a time.
        global _loop_kicking_operator_running

        if _loop_kicking_operator_running:
            self.log.debug("Another loop-kicking operator is already running.")
            return {"PASS_THROUGH"}

        context.window_manager.modal_handler_add(self)
        _loop_kicking_operator_running = True

        wm = context.window_manager
        self.timer = wm.event_timer_add(0.00001, window=context.window)

        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        global _loop_kicking_operator_running

        # If _loop_kicking_operator_running is set to False, someone called
        # erase_async_loop(). This is a signal that we really should stop
        # running.
        if not _loop_kicking_operator_running:
            return {"FINISHED"}

        if event.type != "TIMER":
            return {"PASS_THROUGH"}

        stop_after_this_kick = kick_async_loop()
        if stop_after_this_kick:
            context.window_manager.event_timer_remove(self.timer)
            _loop_kicking_operator_running = False

            self.log.debug("Stopped asyncio loop kicking")
            return {"FINISHED"}

        return {"RUNNING_MODAL"}

    def quit(self):
        """Signals the state machine to stop this operator from running."""
        bpy.context.window_manager.raas_status = "DONE"


# noinspection PyAttributeOutsideInit
class AsyncModalOperatorMixin:
    """Mixin for operators that run a coroutine (async_execute) in the asyncio loop.

    The operator stays modal until the task finishes or quit() is called and
    reports errors through window_manager.raas_status / raas_status_txt.
    """
    async_task = None  # asyncio task running async_execute()
    signalling_future = (
        None  # asyncio future for signalling that we want to cancel everything.
    )
    log = logging.getLogger("%s.AsyncModalOperatorMixin" % __name__)

    _state = "INITIALIZING"
    stop_upon_exception = True

    def invoke(self, context, event):
        context.window_manager.modal_handler_add(self)
        self.timer = context.window_manager.event_timer_add(
            1 / 15, window=context.window
        )

        self.log.info("Starting")
        self._new_async_task(self.async_execute(context))

        return {"RUNNING_MODAL"}

    async def async_execute(self, context):
        """Entry point of the asynchronous operator.

        Implement in a subclass.
        """
        return

    def quit(self):
        """Signals the state machine to stop this operator from running."""
        if bpy.context.window_manager.raas_status != "ERROR":
            bpy.context.window_manager.raas_status = "DONE"
            self.report({'INFO'}, "'%s' finished" % (self.bl_label))

        self._state = "QUIT"

    def execute(self, context):
        context.window_manager.raas_status = "COMMUNICATING"
        context.window_manager.raas_status_txt = ""
        return self.invoke(context, None)

    def modal(self, context, event):
        task = self.async_task

        if self._state != "EXCEPTION" and task and task.done() and not task.cancelled():
            ex = task.exception()
            if ex is not None:
                self._state = "EXCEPTION"
                self.log.error("Exception while running task: %s", ex)

                context.window_manager.raas_status = "ERROR"
                context.window_manager.raas_status_txt = "Exception while running task: %s" % ex

                if self.stop_upon_exception:
                    self.quit()
                    self._finish(context)
                    return {"FINISHED"}

                return {"RUNNING_MODAL"}

        if self._state == "QUIT":
            self._finish(context)
            return {"FINISHED"}

        return {"PASS_THROUGH"}

    def _finish(self, context):
        """Stop the async task and remove the modal timer."""
        self._stop_async_task()
        context.window_manager.event_timer_remove(self.timer)

    def _new_async_task(
        self, async_task: typing.Coroutine, future: asyncio.Future = None
    ):
        """Stops the currently running async task, and starts another one."""

        self.log.debug(
            "Setting up a new task %r, so any existing task must be stopped", async_task
        )
        self._stop_async_task()

        # Start the new task.
        self.signalling_future = future or asyncio.Future()
        self.async_task = asyncio.ensure_future(async_task)
        self.log.debug("Created new task %r", self.async_task)

        # Start the async manager so everything happens.
        ensure_async_loop()

    def _stop_async_task(self):
        """Cancel the running async task and wait until it is finished."""
        self.log.debug("Stopping async task")
        if self.async_task is None:
            self.log.debug("No async task, trivially stopped")
            return

        # Signal that we want to stop.
        self.async_task.cancel()
        if not self.signalling_future.done():
            self.log.info("Signalling that we want to cancel anything that's running.")
            self.signalling_future.cancel()

        # Wait until the asynchronous task is done.
        if not self.async_task.done():
            self.log.info("blocking until async task is done.")
            loop = asyncio.get_event_loop()
            try:
                loop.run_until_complete(self.async_task)
            except asyncio.CancelledError:
                self.log.info("Asynchronous task was cancelled")
                return

        # noinspection PyBroadException
        try:
            self.async_task.result()  # This re-raises any exception of the task.
        except asyncio.CancelledError:
            self.log.info("Asynchronous task was cancelled")
        except Exception:
            self.log.exception("Exception from asynchronous task")


def register():
    """Register the loop-kicking operator."""
    bpy.utils.register_class(AsyncLoopModalOperator)


def unregister():
    """Unregister the loop-kicking operator."""
    bpy.utils.unregister_class(AsyncLoopModalOperator)
