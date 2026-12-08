// Adapted from solidworks-ai-reverse-engineering (R11-02, AGPL-3.0).
using System;
using System.Runtime.InteropServices;

namespace SolidworksExecution.Infrastructure
{
    /// <summary>
    /// Tracks stable per-session COM document identity on the single STA thread using
    /// ISldWorks.IsSame + SolidWorks PID + a strong COM reference, preventing GC-induced
    /// RCW address drift across HTTP requests while immediately rotating the GUID on
    /// document switch, close/reopen, or SolidWorks restart.
    /// </summary>
    public sealed class ReferenceDocumentIdentity
    {
        private object _document;
        private int _processId;
        private string _documentId;

        public string GetDocumentId(object document, int processId, Func<object, object, int> compareObjects)
        {
            if (document == null)
                throw new ArgumentNullException("document", "Document object cannot be null.");
            if (processId <= 0)
                throw new ArgumentException("SolidWorks process ID must be positive.", "processId");
            if (compareObjects == null)
                throw new ArgumentNullException("compareObjects", "Document comparison delegate cannot be null.");

            if (_document != null && _processId == processId)
            {
                int comparison = 0;
                try
                {
                    comparison = compareObjects(_document, document);
                }
                catch (InvalidCastException)
                {
                    Clear();
                }
                catch (COMException error)
                {
                    Clear();
                    // CO_E_OBJNOTCONNECTED means the previously tracked COM document disconnected;
                    // issue a fresh GUID instead of inheriting the stale binding.
                    if (error.ErrorCode != unchecked((int)0x800401FD))
                    {
                        ExecLog.Write("Document identity comparison failed: " + error);
                        throw new InvalidOperationException("Failed to compare SolidWorks document objects; previous identity cleared.", error);
                    }
                }
                catch (Exception error)
                {
                    ExecLog.Write("Document identity comparison failed: " + error);
                    Clear();
                    throw new InvalidOperationException("Failed to compare SolidWorks document objects; previous identity cleared.", error);
                }

                // swObjectSame=1, swObjectNotSame=0
                if (comparison == 1)
                    return _documentId;
                if (comparison != 0)
                {
                    Clear();
                    throw new InvalidOperationException("SolidWorks returned an unexpected IsSame result; previous identity cleared.");
                }
            }

            _document = document;
            _processId = processId;
            _documentId = Guid.NewGuid().ToString("D");
            return _documentId;
        }

        private void Clear()
        {
            _document = null;
            _processId = 0;
            _documentId = null;
        }
    }
}
