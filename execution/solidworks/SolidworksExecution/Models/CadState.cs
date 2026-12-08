using System.Collections.Generic;
using Newtonsoft.Json;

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
        [JsonProperty("update_stamp", NullValueHandling = NullValueHandling.Ignore)]
        public int? UpdateStamp { get; set; }
        public List<string> Features { get; set; }
        public List<string> Dimensions { get; set; }
        // Populated by edge features when deterministic bulk/conditional selection is used.
        public string SelectionMode { get; set; }
        public int? SelectedCount { get; set; }
        public List<int> SelectedEdgeIndices { get; set; }
    }
}
