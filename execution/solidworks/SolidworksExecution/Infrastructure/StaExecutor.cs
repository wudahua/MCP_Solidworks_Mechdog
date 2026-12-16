using System;
using System.Collections.Concurrent;
using System.Threading;

namespace SolidworksExecution.Infrastructure
{
    /// <summary>
    /// Runs delegates on a single, long-lived, dedicated STA thread. (P0.1)
    ///
    /// SolidWorks COM objects must be called from an STA apartment. OWIN / Web API request
    /// threads are MTA, and while COM marshaling lets lightweight calls (e.g. FeatureExtrusion3)
    /// limp across the apartment boundary, heavier or more apartment-sensitive calls fail off-STA:
    /// InsertSheetMetalBaseFlange2 silently returned null and add_edge_feature (edge fillet)
    /// deadlocked (ContextSwitchDeadlock). Routing ALL COM-touching work through one STA thread —
    /// including the GetActiveObject attach — makes the RCW live on the STA, fixing both.
    ///
    /// A single worker thread also serializes COM access, which suits the single-writer,
    /// process-global state model the OperationGuard already assumes.
    /// </summary>
    public sealed class StaExecutor
    {
        public static readonly StaExecutor Instance = new StaExecutor();

        private readonly BlockingCollection<Action> _queue = new BlockingCollection<Action>();
        private int _busy = 0;
        private int _queuedCount = 0;
        private volatile string _activeLabel = "";
        private long _activeStartTicks = 0;

        private StaExecutor()
        {
            var thread = new Thread(Worker)
            {
                IsBackground = true,
                Name = "SolidWorksStaThread"
            };
            thread.SetApartmentState(ApartmentState.STA);
            thread.Start();
        }

        private void Worker()
        {
            // Each job sets its own completion event and captures its own exception, so a throwing
            // job never tears down the worker loop.
            foreach (var work in _queue.GetConsumingEnumerable())
                work();
        }

        /// <summary>Non-blocking busy snapshot for GET /health so long COM calls never freeze health checks.</summary>
        public bool TryGetBusyStatus(out string activeTool, out double elapsedSeconds, out int queueDepth)
        {
            queueDepth = Math.Max(0, Volatile.Read(ref _queuedCount));
            if (Volatile.Read(ref _busy) != 0)
            {
                activeTool = _activeLabel ?? "";
                long startTicks = Interlocked.Read(ref _activeStartTicks);
                elapsedSeconds = startTicks > 0
                    ? Math.Max(0.0, (DateTime.UtcNow.Ticks - startTicks) / (double)TimeSpan.TicksPerSecond)
                    : 0.0;
                return true;
            }
            activeTool = "";
            elapsedSeconds = 0.0;
            return false;
        }

        /// <summary>Marshal <paramref name="func"/> onto the STA thread and block until it returns.</summary>
        public T Run<T>(Func<T> func, string label = null)
        {
            T result = default(T);
            Exception captured = null;
            string jobLabel = label ?? "";
            Interlocked.Increment(ref _queuedCount);
            using (var done = new ManualResetEventSlim(false))
            {
                _queue.Add(() =>
                {
                    Interlocked.Decrement(ref _queuedCount);
                    _activeLabel = jobLabel;
                    Interlocked.Exchange(ref _activeStartTicks, DateTime.UtcNow.Ticks);
                    Volatile.Write(ref _busy, 1);
                    try { result = func(); }
                    catch (Exception ex) { captured = ex; }
                    finally
                    {
                        Volatile.Write(ref _busy, 0);
                        _activeLabel = "";
                        Interlocked.Exchange(ref _activeStartTicks, 0);
                        done.Set();
                    }
                });
                done.Wait();
            }
            if (captured != null)
                throw new InvalidOperationException("STA execution failed: " + captured.Message, captured);
            return result;
        }
    }
}
