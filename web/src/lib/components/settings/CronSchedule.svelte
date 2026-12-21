<script lang="ts">
  /**
   * A job's cron expression, wherever a job is summarised: code, but quieter than
   * the job's name and its requests, which are what the reader decides on.
   */
  let { cron }: { cron: string } = $props();
</script>

<code class="caption cron-schedule">{cron}</code>

<style>
  .cron-schedule {
    white-space: nowrap;
  }
</style>
