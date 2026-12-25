using System.Text.Json.Nodes;
using System.ComponentModel;
using System.Globalization;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;
using Windows.UI;

namespace ChaoxingDesktop;

public sealed class RecordRow : INotifyPropertyChanged
{
    public JsonNode Data { get; private set; }
    public string Title { get; private set; }
    public string Subtitle { get; private set; }
    public string Status { get; private set; }
    public string ToolTip { get; private set; }
    public bool Selected { get; private set; }
    public bool RetrySelectable { get; private set; }
    public Visibility RetrySelectableVisibility => RetrySelectable ? Visibility.Visible : Visibility.Collapsed;
    public string RetryAutomationName => "选择重试：" + Title;
    public double Progress { get; private set; }
    public Visibility ProgressVisibility { get; private set; }
    public SolidColorBrush Background { get; private set; }
    public SolidColorBrush StatusForeground { get; private set; }
    public event PropertyChangedEventHandler? PropertyChanged;
    public string Identity => Data["id"]?.ToString() ?? string.Join("/", new[] { "courseId", "clazzId", "cpi" }.Select(k => J.S(Data, k)));

    internal static bool IsRetryableQuestion(JsonNode data) =>
        J.S(data, "stage") is "pending" or "rejected" or "error" or "manual";

    public void SetSelected(bool value)
    {
        bool next = RetrySelectable && value;
        if (Selected == next) return;
        Selected = next;
        Changed(nameof(Selected));
    }

    public void UpdateFrom(RecordRow next)
    {
        // Preserve the item and its native ProgressBar between media ticks.
        Data = next.Data;
        if (Title != next.Title) { Title = next.Title; Changed(nameof(Title)); Changed(nameof(RetryAutomationName)); }
        if (Subtitle != next.Subtitle) { Subtitle = next.Subtitle; Changed(nameof(Subtitle)); }
        if (Status != next.Status) { Status = next.Status; Changed(nameof(Status)); }
        if (ToolTip != next.ToolTip) { ToolTip = next.ToolTip; Changed(nameof(ToolTip)); }
        if (RetrySelectable != next.RetrySelectable)
        {
            RetrySelectable = next.RetrySelectable;
            Changed(nameof(RetrySelectable));
            Changed(nameof(RetrySelectableVisibility));
        }
        if (Selected != next.Selected) { Selected = next.Selected; Changed(nameof(Selected)); }
        if (Progress != next.Progress) { Progress = next.Progress; Changed(nameof(Progress)); }
        if (ProgressVisibility != next.ProgressVisibility) { ProgressVisibility = next.ProgressVisibility; Changed(nameof(ProgressVisibility)); }
        if (Background.Color != next.Background.Color) { Background = next.Background; Changed(nameof(Background)); }
        if (StatusForeground.Color != next.StatusForeground.Color) { StatusForeground = next.StatusForeground; Changed(nameof(StatusForeground)); }
    }

    private void Changed(string property) => PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(property));
    public RecordRow(JsonNode data, bool course = false, bool ids = false, bool question = false, bool taskCourse = false, bool selected = false)
    {
        Data = data;
        Title = J.S(data, "title", J.S(data, "question"));
        RetrySelectable = question && IsRetryableQuestion(data);
        Selected = question ? RetrySelectable && selected : J.B(data, "selected");
        string brushKey = question
            ? J.S(data, "stage") switch
            {
                "resolved" => "SuccessBrush",
                "error" or "rejected" => "ErrorBrush",
                "pending" or "manual" => "WarningBrush",
                _ => "AccentBrush",
            }
            : J.S(data, "status") switch
            {
                "success" => "SuccessBrush",
                "failed" => "ErrorBrush",
                "pending" or "processed" or "retry" or "stopped" => "WarningBrush",
                "waiting" or "skipped" => "MutedBrush",
                _ => "AccentBrush",
            };
        StatusForeground = (SolidColorBrush)Application.Current.Resources[brushKey];
        Background = (SolidColorBrush)Application.Current.Resources[Selected ? "CourseSelectionBrush" : "SurfaceBrush"];
        var progress = data[course || taskCourse ? "progress" : "media"];
        ProgressVisibility = progress?[course || taskCourse ? "total" : "duration"] != null ? Visibility.Visible : Visibility.Collapsed;
        Progress = course || taskCourse ? 100.0 * J.I(progress, "completed") / Math.Max(1, J.I(progress, "total")) : J.I(progress, "percent");
        ToolTip = Title;
        if (taskCourse)
        {
            Status = J.S(data, "statusText");
            Subtitle = progress == null ? J.S(data, "subtitle") :
                $"已处理 {J.I(progress, "completed")}/{J.I(progress, "total")} · 已确认 {J.I(data, "confirmed")}";
            int overrides = J.I(data, "overrideCount");
            string overrideSummary = J.S(data, "overrideSummary");
            if (overrides > 0)
            {
                Subtitle += $" · 临时配置 {overrides} 项";
                ToolTip = $"{Title}\n本次临时配置：{overrideSummary}\n右键可修改或恢复跟随全局";
            }
            else if (J.S(data, "id") != "all")
            {
                ToolTip = $"{Title}\n右键可临时修改本课本次运行配置";
            }
            if (J.S(data, "status") == "running")
            {
                int pending = J.I(data, "pending"), failed = J.I(data, "failed");
                if (pending > 0) Status += $" · 待核验 {pending}";
                if (failed > 0) Status += $" · 失败 {failed}";
            }
        }
        else if (course)
        {
            Subtitle = J.S(data, "teacher") + " · " + J.S(data, "desc", "班级 " + J.S(data, "clazzId"));
            if (ids) Subtitle += " · 课程 " + J.S(data, "courseId") + " / 班级 " + J.S(data, "clazzId");
            Status = progress?["total"] != null ? $"已完成 {J.I(progress, "completed")} / {J.I(progress, "total")} 章" : J.B(progress, "loading") ? "统计中…" : J.B(progress, "failed") ? "统计失败" : "待统计";
        }
        else if (question)
        {
            if (string.IsNullOrWhiteSpace(Title)) Title = "题干无可显示文字";
            var answer = QuestionAnswer(data);
            Subtitle = answer.Length > 0 ? "答案：" + answer.ReplaceLineEndings("；") : J.S(data, "reason");
            Status = string.Join(" · ", new[] { J.S(data, "stageText"), J.S(data, "sourceText") }.Where(s => s.Length > 0));
        }
        else
        {
            var media = "";
            Status = J.S(data, "statusText", J.S(data, "stageText", J.S(data, "status", J.S(data, "stage"))));
            if (ProgressVisibility == Visibility.Visible)
            {
                media = J.S(progress, "kind") == "Audio" ? "音频" : "视频";
                if (J.I(progress, "mediaTotal") > 1)
                    media += $" {J.I(progress, "mediaIndex")}/{J.I(progress, "mediaTotal")}";
                media += $" · {MediaTime(progress, "position")} / {MediaTime(progress, "duration")} · {J.S(progress, "statusText")} · {J.S(progress, "name")}";
            }
            Subtitle = string.Join(" · ", new[] { media, J.S(data, "course"), J.S(data, "chapter"), J.S(data, "reason") }.Where(s => s.Length > 0));
        }
    }

    internal static string QuestionAnswer(JsonNode data)
    {
        string answer = J.S(data, "answer");
        string letters = J.S(data, "answer_letters");
        if (letters.Length == 0) return answer;
        string options = string.Join("、", letters.ToCharArray());
        return answer.Length > 0 ? options + " · " + answer : options;
    }

    private static string MediaTime(JsonNode? media, string key)
    {
        double.TryParse(J.S(media, key), NumberStyles.Float, CultureInfo.InvariantCulture, out double seconds);
        var wholeSeconds = (long)seconds;
        return $"{wholeSeconds / 60}:{wholeSeconds % 60:00}";
    }
}
