<script lang="ts">
  /** Settings → Devices: sign a phone in to the app with a QR code from this session. */
  import { Button, Card } from '@minot/ui';
  import PairingDialog from './PairingDialog.svelte';

  interface Props {
    /** Called once a phone signs in, to reload the device list. */
    onChanged: () => void | Promise<void>;
    /** A request answered 401: the page ends the session. */
    onAuthLost: () => void;
  }

  let { onChanged, onAuthLost }: Props = $props();

  let open = $state(false);
</script>

<Card title="Add a phone" description="Sign in to the Istota iPhone app by scanning a code.">
  <div>
    <Button variant="secondary" onclick={() => (open = true)}>Show sign-in code</Button>
  </div>
</Card>

<PairingDialog bind:open {onChanged} {onAuthLost} />
