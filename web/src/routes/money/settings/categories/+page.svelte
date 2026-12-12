<script lang="ts">
  import { SettingsLayout } from '@minot/ui';
  import CategoriesCard from '$lib/components/money/CategoriesCard.svelte';
  import TagsCard from '$lib/components/money/TagsCard.svelte';

  // Each card loads its own data and owns its own writes, as on Transactions.
</script>

<SettingsLayout
  title="Categories"
  description="The categories and tags transaction rules classify into. A category decides the account a transaction books to, in every ledger or per ledger."
>
  <CategoriesCard />
  <TagsCard />
</SettingsLayout>
