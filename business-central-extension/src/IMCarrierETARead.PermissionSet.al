permissionset 50010 "IM Carrier ETA Read"
{
    Assignable = true;
    Caption = 'IM Carrier ETA Read';

    // For planners, so purchase order lines can show the carrier dates.
    Permissions =
        tabledata "IM Carrier ETA" = R;
}
