<?php
/**
 * Lets the SEO autopilot set Yoast focus keyphrase, SEO title and meta description
 * through the WordPress REST API. Paste into WPCode (PHP snippet, "Run everywhere")
 * or save as wp-content/mu-plugins/yoast-rest-fields.php.
 */
add_action( 'init', function () {
	foreach ( array( '_yoast_wpseo_focuskw', '_yoast_wpseo_title', '_yoast_wpseo_metadesc' ) as $key ) {
		register_post_meta( 'post', $key, array(
			'show_in_rest'  => true,
			'single'        => true,
			'type'          => 'string',
			'auth_callback' => function () {
				return current_user_can( 'edit_posts' );
			},
		) );
	}
} );
