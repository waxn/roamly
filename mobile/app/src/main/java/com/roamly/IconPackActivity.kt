package com.roamly

import android.app.Activity
import android.os.Bundle

/**
 * No-UI marker so launchers (Niagara, Nova, ADW, Lawnchair…) list Roamly in their
 * icon-pack picker. The pack's map is assets/appfilter.xml. Opens nothing.
 */
class IconPackActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        finish()
    }
}
