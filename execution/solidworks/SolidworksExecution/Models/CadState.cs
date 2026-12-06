using System.Collections.Generic;

namespace SolidworksExecution.Models
{
    public class CadState
    {
        public int StateVersion { get; set; }
        public string ActiveDocument { get; set; }
        // Full path is the saved-document identity used by compare guards; empty for unsaved docs.
        public string ActiveDocumentPath { get; set; }
        public string DocumentType { get; set; }
        public string ActiveSketch { get; set; }
        public List<string> Features { get; set; }
        public List<string> Dimensions { get; set; }
    }
}
