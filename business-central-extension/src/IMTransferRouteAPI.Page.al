page 50005 "IM Transfer Route API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Transfer Route Time';
    EntitySetCaption = 'Transfer Route Times';
    EntityName = 'transferRouteTime';
    EntitySetName = 'transferRouteTimes';
    ODataKeyFields = SystemId;
    SourceTable = "Transfer Route";
    Editable = false;
    InsertAllowed = false;
    ModifyAllowed = false;
    DeleteAllowed = false;
    Extensible = false;

    layout
    {
        area(Content)
        {
            repeater(Group)
            {
                field(id; Rec.SystemId)
                {
                    Caption = 'Id';
                }
                field(fromLocationCode; Rec."Transfer-from Code")
                {
                    Caption = 'From Location Code';
                }
                field(toLocationCode; Rec."Transfer-to Code")
                {
                    Caption = 'To Location Code';
                }
                field(transitDays; TransitDays)
                {
                    Caption = 'Transit Days';
                }
            }
        }
    }

    var
        TransitDays: Integer;

    trigger OnAfterGetRecord()
    var
        Service: Record "Shipping Agent Services";
        FromLocation: Record Location;
        ToLocation: Record Location;
        Arrival: Date;
    begin
        // -1 means the route has no shipping time, so no date can be promised.
        TransitDays := -1;
        if not Service.Get(Rec."Shipping Agent Code", Rec."Shipping Agent Service Code") then
            exit;
        if Format(Service."Shipping Time") = '' then
            exit;
        Arrival := Today();
        if FromLocation.Get(Rec."Transfer-from Code") then
            if Format(FromLocation."Outbound Whse. Handling Time") <> '' then
                Arrival := CalcDate(FromLocation."Outbound Whse. Handling Time", Arrival);
        Arrival := CalcDate(Service."Shipping Time", Arrival);
        if ToLocation.Get(Rec."Transfer-to Code") then
            if Format(ToLocation."Inbound Whse. Handling Time") <> '' then
                Arrival := CalcDate(ToLocation."Inbound Whse. Handling Time", Arrival);
        TransitDays := Arrival - Today();
    end;
}
