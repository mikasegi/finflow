<script lang="ts">
	import favicon from '$lib/assets/favicon.svg';

	let { children } = $props();
	export const prerender = true;
	export const ssr = false;
	export const trailingSlash = 'always';
</script>

<svelte:head>
	<link rel="icon" href={favicon} />
</svelte:head>

{@render children()}
